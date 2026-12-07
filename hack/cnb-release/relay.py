#!/usr/bin/env python3
"""GHA fetches missing raw bytes; server publishes resources or builds offline packages."""
import argparse,base64,hashlib,json,os,re,shutil,stat,subprocess,tempfile,time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import Request

import artifact_receive
import client_config
import inventory
import namespace
import phase_log
import previous_ready
import raw_fetch
import registry_metadata
import relay_transport
import release
import ssh_auth
import ssh_transfer


def require(ok):
    if not ok:raise ValueError('fingerprinted server preparation rejected')


def write(path,value):
    path=namespace.unlinked(path);require(not path.exists())
    with path.open('xb')as stream:stream.write(namespace.canonical(value)+b'\n')
    return namespace.sha(path)



def _bootstrap_copy(bundle,source,checksum):
    source=namespace.regular(source,relay_transport.LIMIT)
    require(isinstance(checksum,str)and re.fullmatch('[0-9a-f]{64}',checksum)and namespace.sha(source)==checksum)
    target=namespace.unlinked(bundle/checksum)
    if target.exists():require(namespace.regular(target,relay_transport.LIMIT).stat().st_size==source.stat().st_size and namespace.sha(target)==checksum)
    else:
        with source.open('rb')as src,target.open('xb')as dst:shutil.copyfileobj(src,dst,1024**2)
    require(namespace.sha(target)==checksum);target.chmod(0o400)
    return {'path':checksum,'sha256':checksum,'size':target.stat().st_size}


def source_bundle(lock,manifest_path,work,previous_files=(),image_metadata=()):
    release.verify_preparers(lock['preparer_sha256'])
    require(set(relay_transport.SOURCE_FILES).issubset(lock['preparer_sha256']))
    bundle=namespace.directory(work/'bootstrap',work);codes={};files={}
    for name in relay_transport.MODULES:
        filename=name+'.py';source=release.HERE/filename;checksum=lock['preparer_sha256'][filename]
        require(namespace.sha(source)==checksum);codes[name]=checksum
        files[checksum]=_bootstrap_copy(bundle,source,checksum)
    checksum=namespace.sha(manifest_path);files[checksum]=_bootstrap_copy(bundle,manifest_path,checksum)
    metadata_rows=[]
    for name,source in image_metadata:
        checksum=namespace.sha(source);files[checksum]=_bootstrap_copy(bundle,source,checksum);metadata_rows.append({'path':name,'sha256':checksum,'size':files[checksum]['size']})
    for source in previous_files:
        checksum=namespace.sha(source);files[checksum]=_bootstrap_copy(bundle,source,checksum)
    require({path.name for path in bundle.iterdir()}==set(files))
    plan={'schema_version':1,'files':list(files.values())};plan_path=work/'bootstrap.json';digest=write(plan_path,plan)
    return codes,plan_path,digest,bundle,metadata_rows


def tool(root,environment,*,opener=None,existing=None):
    checksum=environment.get('TOSUTIL_SHA256','');url=ssh_auth.validate_url(environment.get('TOSUTIL_URL',''))
    require(re.fullmatch('[0-9a-f]{64}',checksum));path=root/'tosutil';total=0;actual=hashlib.sha256()
    if existing is not None:
        source=namespace.regular(existing,256*1024**2);total=client_config.exact_client(source,checksum);require(total is not None)
        shutil.copyfile(source,path);path.chmod(0o500);return path,checksum,total
    with (opener or inventory._safe_open)(Request(url),timeout=60)as response,path.open('xb')as output:
        while True:
            body=response.read(1024**2)
            if not body:break
            total+=len(body);require(total<=256*1024**2);output.write(body);actual.update(body)
    require(total>=64 and actual.hexdigest()==checksum);path.chmod(0o500)
    require(client_config.exact_client(path,checksum)==total)
    return path,checksum,total


def opaque_config(client,root,environment):
    path=namespace.unlinked(root/'ephemeral-gha.config');require(not path.exists())
    for key in('TOS_ACCESS_KEY','TOS_SECRET_KEY','TOS_ENDPOINT','TOS_REGION'):
        value=environment.get(key,'');require(isinstance(value,str)and value and len(value)<=4096 and not any(c in value for c in'\r\n\x00'))
    descriptor=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_NOFOLLOW',0),0o600);os.close(descriptor)
    try:
        argv=[str(client),'config','-i',environment['TOS_ACCESS_KEY'],'-k',environment['TOS_SECRET_KEY'],
            '-e',environment['TOS_ENDPOINT'],'-re',environment['TOS_REGION'],'-conf='+str(path)]
        child={key:environment[key]for key in('PATH','HOME','LANG','LC_ALL')if key in environment};child['TMPDIR']=str(root)
        result=subprocess.run(argv,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=child,timeout=30);require(result.returncode==0)
        info=path.lstat();require(stat.S_ISREG(info.st_mode)and info.st_nlink==1 and info.st_uid==os.geteuid()and 0<info.st_size<=65536)
        path.chmod(0o600);return bytearray(path.read_bytes())
    finally:path.unlink(missing_ok=True);require(not path.exists()and not path.is_symlink())



class ToolFailure(ValueError):
    def __init__(self,name,phase,cause='validation'):
        self.tool=name if name in('tosutil','crane')else'unknown'
        self.phase=phase if phase in('source','status','reserve','handoff','stage')else'source'
        self.cause=cause if isinstance(cause,str)and re.fullmatch('[a-z0-9_-]{1,64}',cause)else'validation'
        super().__init__('relay_tool_failed:'+self.tool+':'+self.phase)
    def record(self):
        return dict(stage='relay_tool_failed',tool=self.tool,phase=self.phase,cause=self.cause,exit_code=2)


@contextmanager
def tool_step(name,phase):
    try:yield
    except ToolFailure:raise
    except artifact_receive.Failure as error:raise ToolFailure(name,phase,'artifact_'+error.phase)from None
    except relay_transport.RelayFailure as error:raise ToolFailure(name,phase,'relay_'+error.phase)from None
    except TimeoutError:raise ToolFailure(name,phase,'deadline')from None
    except Exception:raise ToolFailure(name,phase)from None


def crane_tool(lock,environment,*,runner=None):
    """Inspect versioned Go build info without executing the candidate binary."""
    with tool_step('crane','source'):
        tool=lock['tools']['crane'];module,package=release.tool_module(tool)
        require(not tool.get('install_from_source',False)and re.fullmatch('v[0-9]+[.][0-9]+[.][0-9]+',tool['version']))
        path=namespace.regular(shutil.which('crane'),256*1024**2);checksum=namespace.sha(path)
        size=client_config.exact_client(path,checksum);require(size is not None)
        child={k:environment[k]for k in('PATH','LANG','LC_ALL')if k in environment}
        child.update(GOTOOLCHAIN='local',GOENV='off',GOWORK='off')
        result=(runner or subprocess.run)(['go','version','-m','-json',str(path)],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=child,timeout=15)
        require(result.returncode==0 and len(result.stdout)<=128*1024)
        value=json.loads(result.stdout);main=value['Main'];settings=value['Settings']
        target={key:[row['Value']for row in settings if row.get('Key')==key]for key in('GOOS','GOARCH')}
        require(value['Path']==tool['module']and main['Path']==module and main['Version']==tool['version']and main.get('Replace')is None
            and re.fullmatch('h1:[A-Za-z0-9+/]{43}=',main['Sum'])and re.fullmatch('go1[.][0-9]+[.][0-9]+',value['GoVersion'])
            and target=={'GOOS':['linux'],'GOARCH':['amd64']})
        require(namespace.sha(path)==checksum)
        origin=dict(kind='versioned-go-buildinfo',module=tool['module'],module_root=module,package=package,version=tool['version'],
                    module_sum=main['Sum'],go_version=value['GoVersion'],goos='linux',goarch='amd64',sha256=checksum)
        return path,checksum,size,origin


def ensure_tool(session,name,source,checksum,size,*,context,manifest_sha256,lock_sha256,source_proof,environment,work,handoff,log):
    with tool_step(name,'source'):
        require(name in('tosutil','crane'));namespace.context(context)
        require(all(isinstance(v,str)and re.fullmatch('[0-9a-f]{64}',v)for v in(manifest_sha256,lock_sha256))
                and isinstance(source_proof,dict)and source_proof.get('sha256')==checksum)
        source=namespace.regular(source,256*1024**2)
        require(client_config.exact_client(source,checksum)==size)
        scope=namespace.directory(Path(work)/'tools',Path(work));scope=namespace.directory(scope/name,Path(work))
        proof=dict(schema_version=1,kind='tool-handoff',tool=name,context=context,manifest_sha256=manifest_sha256,lock_sha256=lock_sha256,
                   binary=dict(path=source.name,sha256=checksum,bytes=size,format='ELF64-LE-AMD64'),source=source_proof)
        proof_path=scope/'source.json';proof_sha=write(proof_path,proof)
    operation='client'if name=='tosutil'else'crane'
    def status():
        value=session.request(operation+'-info')
        require(set(value)=={'schema_version','state','sha256','bytes','elf_amd64'}and type(value['schema_version'])is int and value['schema_version']==1 and value['sha256']==checksum
                and type(value['bytes'])is int)
        if value['state']=='pinned_client_missing':require(value['bytes']==0 and value['elf_amd64']is False)
        else:require(value['state']in('pinned_client_present','pinned_client_staged')and value['bytes']==size and value['elf_amd64']is True)
        return value
    with tool_step(name,'status'):state=status()
    reused=state['state']!='pinned_client_missing';transferred=None
    if not reused:
        with tool_step(name,'handoff'):require(callable(handoff))
        with tool_step(name,'reserve'):
            budget=session.request('reserve-'+operation,bytes=size)
            client_config.validate_tool_budget(budget,name,checksum,size)
        with tool_step(name,'handoff'),log.phase(name+'_handoff',bytes=size):
            plan_path=scope/'transfer.json';plan_sha=write(plan_path,dict(schema_version=1,files=[dict(path=source.name,sha256=checksum,size=size)]))
            transferred=handoff(plan_path=plan_path,plan_sha=plan_sha,data_root=source.parent,environment=environment,context=context,
                manifest_sha256=manifest_sha256,provenance_sha256=proof_sha,reservation=budget['reservation_id'],budget=budget,work_root=work)
            require(transferred.get('verified')is True and transferred.get('plan_sha256')==plan_sha
                    and len(transferred.get('files',[]))==1 and {r['sha256']:r['size']for r in transferred['files']}=={checksum:size})
        with tool_step(name,'stage'):
            state=status();require(state['state']!='pinned_client_missing')
    receipt=dict(schema_version=1,kind='tool-handoff-receipt',tool=name,verified=True,reused_server_tool=reused,
                 provenance_sha256=proof_sha,source=proof,server_status=state,handoff=transferred)
    with tool_step(name,'stage'):write(scope/'receipt.json',receipt)
    return receipt


def _package(args,environment,log,handoff=None):
    require((args.kind,args.architecture)in(('resources','amd64'),('resources','arm64'),('dependencies','amd64'),('dependencies','arm64'),('images','all'),('metadata','all')))
    require(args.kind!='resources' or callable(handoff))
    manifest_path=namespace.regular(args.manifest,4*1024**2);raw=manifest_path.read_bytes();manifest=json.loads(raw);inventory.validate_manifest(manifest)
    lock=json.loads(namespace.regular(args.lock,4*1024**2).read_bytes())
    require(manifest['lock_sha256']==namespace.sha(args.lock))
    if args.kind=='metadata':release.verify_prepared(manifest,Path(args.repo),manifest['release'],Path(args.console)if args.console else None)
    context=namespace.context({'release':manifest['release'],'snapshot':manifest['snapshot'],'run_id':environment.get('GITHUB_RUN_ID',''),
        'attempt':int(environment.get('GITHUB_RUN_ATTEMPT','0')),'source':environment.get('GITHUB_SHA','')})
    work=namespace.unlinked(args.work_dir);require(not work.exists());work.mkdir(mode=0o700)
    previous_files=[];previous=None
    prior_manifest=Path(getattr(args,'previous_manifest',None)or release.HERE/'cnb-release.json')
    prior_lock=Path(getattr(args,'previous_lock',None)or release.HERE/'lock.json')
    if prior_manifest.exists():
        require(prior_lock.exists());previous=previous_ready.validate(namespace.regular(prior_manifest,4*1024**2).read_bytes(),namespace.regular(prior_lock,4*1024**2).read_bytes())
        previous_files=[prior_manifest,prior_lock]
        if previous['dependency_mirror']not in args.mirrors:args.mirrors.append(previous['dependency_mirror'])
    image_metadata=[];image_inventory=None;crane=None
    if args.kind=='images':
        crane=crane_tool(lock,environment)
        with tempfile.TemporaryDirectory(prefix='cnb-public-registry-')as temporary:
            fetcher=registry_metadata.AnonymousCrane(crane[0],Path(temporary)/'auth')
            image_inventory=registry_metadata.fetch_metadata(manifest['images'],manifest['image_architectures'],work/'image-metadata',fetcher)
        image_metadata=[(path.relative_to(work/'image-metadata').as_posix(),path)for path in sorted((work/'image-metadata').rglob('*'))if path.is_file()]
    with log.phase('source_verify'):codes,plan,plan_sha,bundle,metadata_rows=source_bundle(lock,manifest_path,work,previous_files,image_metadata)
    receiver=release.HERE/'ssh_receiver.py';receiver_sha=lock['preparer_sha256']['ssh_receiver.py']
    with log.phase('ssh_bootstrap'):
        ssh_transfer.transfer(plan,plan_sha,bundle,receiver,receiver_sha,environment)
    with log.phase('tool_download')as progress:
        with tool_step('tosutil','source'):
            client,pin,size=tool(work,environment,existing=getattr(args,'tosutil',None));progress['bytes']=size
            require(environment.get('TOSUTIL_SHA256')==pin)
            client_origin=dict(kind='official-sha256-pinned-url',url=ssh_auth.validate_url(environment.get('TOSUTIL_URL','')),sha256=pin,pin_input='TOSUTIL_SHA256')
    initial={'context':context,'manifest_sha256':namespace.sha(manifest_path),'kind':args.kind,'architecture':args.architecture,
        'mirrors':args.mirrors,'tos_prefix':args.tos_prefix,'client_sha256':pin,'verified_memfd_client_sha256':pin,'previous_manifest_sha256':previous['manifest_sha256']if previous else None,'previous_lock_sha256':previous['lock_sha256']if previous else None,'image_metadata':metadata_rows,'crane_sha256':crane[1]if crane else None,'blob_sources':image_inventory['blob_sources']if image_inventory else {}}
    with relay_transport.Session(release.HERE,codes,environment,initial,events=lambda value:log.record(value))as session:
        ensure_tool(session,'tosutil',client,pin,size,context=context,manifest_sha256=initial['manifest_sha256'],lock_sha256=namespace.sha(args.lock),
            source_proof=client_origin,environment=environment,work=work,handoff=handoff,log=log)
        if args.kind=='images'and any(reference.startswith('registry.cn-hangzhou.aliyuncs.com/goodrain/')for reference in manifest['images'].values()):
            ensure_tool(session,'crane',crane[0],crane[1],crane[2],context=context,manifest_sha256=initial['manifest_sha256'],lock_sha256=namespace.sha(args.lock),
                source_proof=crane[3],environment=environment,work=work,handoff=handoff,log=log)
        with log.phase('server_raw_plan'):server_plan=session.request('plan')
        # Fail compatibility/all-missing-anchor issues BEFORE any upstream SDK or
        # long incoming CAS transfer. No public-only/no-auth reuse is accepted.
        opaque=opaque_config(client,work,environment)
        try:
            gate=session.request('client-gate',tos_config_b64=base64.b64encode(opaque).decode(),tos_config_sha256=hashlib.sha256(opaque).hexdigest())
            require(gate['stat_succeeded']is True and gate['memfd_config_read_accepted']is True)
        finally:opaque[:]=b'\x00'*len(opaque)
        if args.kind=='metadata':
            opaque=opaque_config(client,work,environment)
            try:
                with log.phase('ready_metadata'):part=session.request('complete',tos_config_b64=base64.b64encode(opaque).decode(),tos_config_sha256=hashlib.sha256(opaque).hexdigest())
            finally:opaque[:]=b'\x00'*len(opaque)
            write(Path(args.output),part)
            return part
        plan_path=work/'raw-plan.json';server_sha=write(plan_path,server_plan)
        with log.phase('gha_raw_fetch')as progress:
            if args.kind in('dependencies','resources'):
                received=raw_fetch.fetch_server_missing(manifest_path,namespace.sha(manifest_path),plan_path,server_sha,args.architecture,args.mirrors,work/'missing')
                progress['bytes']=sum(row['bytes']for row in received['resources'])
            else:
                with tempfile.TemporaryDirectory(prefix='cnb-public-missing-')as temporary:
                    fetcher=registry_metadata.AnonymousCrane(crane[0],Path(temporary)/'auth')
                    transfer=registry_metadata.download_missing(server_plan,image_inventory,work/'missing',fetcher)
                digest=write(work/'missing/transfer-manifest.json',transfer)
                received={'transfer_manifest':transfer,'transfer_manifest_sha256':digest}
                progress['bytes']=sum(row['size']for row in transfer['files'])
        with log.phase('disk_preflight'):budget=session.request('reserve',receipt=received if args.kind in('dependencies','resources')else received['transfer_manifest'])
        transfer=received['transfer_manifest']
        if transfer['files']:
            with log.phase('artifact_handoff' if handoff is not None else 'ssh_data_transfer',bytes=sum(row['size']for row in transfer['files'])):
                if handoff is None:
                    ssh_transfer.transfer(work/'missing/transfer-manifest.json',received['transfer_manifest_sha256'],work/'missing',receiver,receiver_sha,environment,
                        reservation=budget['reservation_id'],maximum_parallel=4,budget=budget,timeout=120,timing_context=(args.architecture,context['attempt']),event_sink=log.record)
                else:
                    # Callback completes while THIS Session retains the COMMON pack lease.
                    handoff_result=handoff(plan_path=work/'missing/transfer-manifest.json',plan_sha=received['transfer_manifest_sha256'],data_root=work/'missing',
                        environment=environment,context=context,manifest_sha256=namespace.sha(manifest_path),provenance_sha256=server_sha,
                        reservation=budget['reservation_id'],budget=budget,work_root=work)
                    require(isinstance(handoff_result,dict) and handoff_result.get('verified') is True
                        and handoff_result.get('plan_sha256') == received['transfer_manifest_sha256']
                        and {row['sha256']:row['size'] for row in handoff_result.get('files',[])} == budget['files'])

        opaque=opaque_config(client,work,environment)
        try:
            with log.phase('raw_publication' if args.kind=='resources' else 'package_publication'):
                part=session.request('complete',tos_config_b64=base64.b64encode(opaque).decode(),tos_config_sha256=hashlib.sha256(opaque).hexdigest())
        finally:opaque[:]=b'\x00'*len(opaque)
    write(Path(args.output),part)
    return part


def package(args,environment=None,*,handoff=None):
    environment=dict(os.environ)if environment is None else environment
    log=phase_log.Log(args.architecture,int(environment.get('GITHUB_RUN_ATTEMPT','0')),emit=lambda value:print(json.dumps(value,sort_keys=True),flush=True))
    if handoff is None and getattr(args,'artifact_upload_action',None):
        import artifact_handoff
        import artifact_upload
        # release.py's exact preparer allowlist must explicitly include these modules.
        lock=json.loads(namespace.regular(args.lock,4*1024**2).read_bytes())
        try:release.verify_preparers(lock['preparer_sha256'])
        except (ValueError,KeyError):raise artifact_receive.Failure('source') from None
        required={'artifact_handoff.py','artifact_receive.py','artifact_upload.py'}
        artifact_receive.require(required.issubset(lock['preparer_sha256']),'source')
        pins={name+'.py':lock['preparer_sha256'][name+'.py'] for name in artifact_handoff.MODULES}
        maximum=getattr(args,'handoff_max_artifacts',498);seconds=getattr(args,'handoff_timeout_seconds',21600)
        artifact_receive.require(type(maximum)is int and 1<=maximum<=498 and type(seconds)is int and 1800<=seconds<=21600,'budget')
        started=time.monotonic();used=0
        def upload(name,stage):
            nonlocal used
            result=artifact_upload.action_upload(name,stage,environment,args.artifact_upload_action);used+=1;return result
        def handoff(**values):
            receipts=namespace.directory(Path(values['work_root'])/'handoff-receipts',Path(values['work_root']))
            remaining=seconds-int(time.monotonic()-started)
            artifact_receive.require(remaining>0,'deadline')
            return artifact_handoff.transfer(**values,source_root=release.HERE,pins=pins,receipt_dir=receipts,
                summary=environment.get('GITHUB_STEP_SUMMARY'),max_artifacts=maximum-used,
                total_timeout_seconds=remaining,upload=upload)
    try:return _package(args,environment,log,handoff=handoff)
    finally:
        if environment.get('GITHUB_STEP_SUMMARY'):log.write_summary(environment['GITHUB_STEP_SUMMARY'])


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=('package','metadata'))
    for name in('manifest','lock','kind','architecture','work-dir','output','tos-prefix'):parser.add_argument('--'+name,required=True)
    parser.add_argument('--mirror',action='append',dest='mirrors',default=[])
    parser.add_argument('--handoff-max-artifacts',type=int,default=498,help='remaining artifact capacity for this job, at most 498');parser.add_argument('--handoff-timeout-seconds',type=int,default=21600,help='whole handoff budget, 1800..21600 seconds');parser.add_argument('--artifact-upload-action',help='pinned official upload-artifact dist/upload/index.js; opt in to HTTPS handoff');parser.add_argument('--tosutil');parser.add_argument('--previous-manifest');parser.add_argument('--previous-lock');parser.add_argument('--repo',default='.');parser.add_argument('--console');args=parser.parse_args()
    try:package(args);return 0
    except ToolFailure as error:print(json.dumps(error.record(),sort_keys=True));return 2
    except artifact_receive.Failure as error:print(json.dumps(error.record(),sort_keys=True));return 2
    except relay_transport.RelayFailure as error:print(json.dumps(error.record(),sort_keys=True));return 2
    except ssh_auth.ProbeDiagnostic as error:print(json.dumps(error.record(),sort_keys=True));return 2
    except BaseException:print(json.dumps({'stage':'server_preparation_failed','exit_code':2},sort_keys=True));return 2


if __name__=='__main__':raise SystemExit(main())

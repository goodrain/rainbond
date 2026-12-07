"""C-owned offline transaction over unchanged B SSH/artifact APIs."""
import argparse,base64,copy,hashlib,json,os,shutil,tempfile
from pathlib import Path
import namespace,registry_metadata,ssh_transfer,artifact_handoff,artifact_upload,relay
import offline_transport
import offline_sdk
import offline_port


def run(job,code_root,work,environment,*,bootstrap=ssh_transfer.transfer,session_factory=offline_transport.Session,
        handoff=artifact_handoff.transfer,ssh_handoff=ssh_transfer.transfer,download=None,opaque_factory=relay.opaque_config,sdk_fetcher=offline_sdk.fetch_missing):
    root=Path(code_root);work=Path(work);work.mkdir(mode=0o700)
    environment=offline_port.effective_environment(environment)
    codes={n:namespace.sha(namespace.regular(root/(n+'.py'),4*1024**2))for n in offline_transport.MODULES}
    job=copy.deepcopy(job);context=job['context'];public_files=[root/(n+'.py')for n in offline_transport.MODULES]
    if job.get('runtime_modules_sha256')is not None and job['runtime_modules_sha256']!=codes:raise ValueError('prepared runtime module fingerprints differ')
    job['runtime_modules_sha256']=codes
    local={}
    for row in job.get('runtime_inputs',[]):
        p=namespace.regular(row['path'],256*1024**2)
        if namespace.sha(p)!=row['sha256']or p.stat().st_size!=row['size']:raise ValueError('runtime input differs')
        local[row['sha256']]=p
    job['runtime_inputs']=[{'sha256':r['sha256'],'size':r['size']}for r in job.get('runtime_inputs',[])]
    for row in job['bootstrap_inputs']:
        p=namespace.regular(row['path'],4*1024**2)
        if namespace.sha(p)!=row['sha256']or p.stat().st_size!=row['size']:raise ValueError('prepared metadata differs')
        public_files.append(p)
    job_raw=namespace.canonical(job);job_sha=hashlib.sha256(job_raw).hexdigest();job_file=work/'job.json'
    if len(job_raw)>4*1024**2:raise ValueError('bounded server job required')
    job_file.write_bytes(job_raw);public_files.append(job_file)
    staging=work/'bootstrap';staging.mkdir(mode=0o700);rows={}
    for p in public_files:
        digest=namespace.sha(p);out=staging/digest
        if not out.exists():shutil.copyfile(p,out)
        rows[digest]={'path':digest,'sha256':digest,'size':p.stat().st_size}
    plan=work/'bootstrap.json';plan.write_bytes(namespace.canonical({'schema_version':1,'files':list(rows.values())}))
    receiver=root/'ssh_receiver.py';receiver_sha=namespace.sha(receiver)
    bootstrap(plan,namespace.sha(plan),staging,receiver,receiver_sha,environment)
    initial={'context':context,'job_sha256':job_sha,'client_sha256':job['client_sha256'],'tos_prefix':job['tos_prefix'],'runtime_modules_sha256':codes}
    def transfer_rows(rows):return {'schema_version':1,'files':[{'path':'blobs/sha256/'+r['digest'][7:],'sha256':r['digest'][7:],'size':r['size']}for r in rows]}
    def send(transfer,folder,budget,phase):
        small=[r for r in transfer['files']if r['size']<=512*1024**2];large=[r for r in transfer['files']if r['size']>512*1024**2]
        for label,group in(('artifact',small),('ssh-large',large)):
            if not group:continue
            path=work/(phase+'-'+label+'-plan.json');path.write_bytes(namespace.canonical({'schema_version':1,'files':group}))
            if label=='artifact':
                artifact_root=work/(phase+'-artifacts');artifact_root.mkdir(mode=0o700,exist_ok=True)
                pins={n+'.py':namespace.sha(root/(n+'.py'))for n in artifact_handoff.MODULES}
                uploader=lambda name,stage:artifact_upload.action_upload(name,stage,environment,job['artifact_upload_action'])
                own_budget=dict(budget,files={r['sha256']:r['size']for r in group})
                handoff(path,namespace.sha(path),folder,environment,context=context,manifest_sha256=job['cnb']['sha256'],
                    provenance_sha256=job['published']['sha256'],reservation=budget['reservation_id'],budget=own_budget,
                    source_root=root,pins=pins,upload=uploader,work_root=artifact_root)
            else:ssh_handoff(path,namespace.sha(path),folder,receiver,receiver_sha,environment,
                    reservation=budget['reservation_id'],maximum_parallel=1,budget=budget,timeout=15000)
    def checked_plan(session):
        remote=session.request('plan');required={r['digest'][7:]:r['size']for r in remote['required']}
        if required!=job['expected_required']:raise ValueError('server requested a different fixed graph/runtime set')
        missing=remote['missing'];files={r['digest'][7:]:r['size']for r in missing}
        if len(files)!=len(missing)or any(required.get(k)!=v for k,v in files.items()):raise ValueError('unexpected missing object set')
        return missing
    with session_factory(root,codes,environment,initial)as session:
        missing=checked_plan(session);budget=session.request('reserve',receipt=transfer_rows(missing))
        tools=[r for r in missing if r['digest'][7:]in local]
        tool_root=work/'runtime';(tool_root/'blobs/sha256').mkdir(mode=0o700,parents=True)
        for row in tools:shutil.copyfile(local[row['digest'][7:]],tool_root/'blobs/sha256'/row['digest'][7:])
        send(transfer_rows(tools),tool_root,budget,'runtime')
        opaque=opaque_factory(Path(job['runner_tosutil']),work,environment)
        def authenticated(op):return session.request(op,tos_config_b64=base64.b64encode(opaque).decode(),tos_config_sha256=hashlib.sha256(opaque).hexdigest())
        try:
            authenticated('client-gate')
            resolution=session.request('resolve-sdk')
            if not resolution['complete']:
                receipt,sdk_root=sdk_fetcher(resolution,job['sdk_plans'],work/'sdk-missing')
                sdk_budget=session.request('reserve-sdk',receipt=receipt)
                unique={r['sha256']:r['size']for r in receipt['files']}
                send({'schema_version':1,'files':[{'path':'blobs/sha256/'+h,'sha256':h,'size':size}for h,size in unique.items()]},sdk_root,sdk_budget,'sdk')
                authenticated('complete-sdk')
            return _complete_graph(session,checked_plan(session),job,work,download,send,authenticated,transfer_rows)
        finally:opaque[:]=b'\0'*len(opaque)


def _complete_graph(session,missing,job,work,download,send,authenticated,transfer_rows):
        transfer=transfer_rows(missing);budget=session.request('reserve',receipt=transfer)
        folder=work/'missing';(folder/'blobs/sha256').mkdir(mode=0o700,parents=True)
        with tempfile.TemporaryDirectory(prefix='offline-anonymous-',dir=work)as tmp:
            fetcher=None if download or not missing else registry_metadata.AnonymousCrane(job['runner_crane'],Path(tmp)/'auth')
            for row in missing:
                p=folder/'blobs/sha256'/row['digest'][7:]
                if download:download(row,p)
                else:
                    source=next(v for v in row['sources']if v['kind']=='blob')['reference']
                    with p.open('xb')as output:fetcher.stream('blob',source,output,row['size'])
                if p.stat().st_size!=row['size']or namespace.sha(p)!=row['digest'][7:]:raise ValueError('missing original bytes differ')
        send(transfer,folder,budget,'graph')
        return authenticated('complete')


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in('job','sha256','code-root','work-dir','output'):p.add_argument('--'+name,required=True)
    a=p.parse_args();data=Path(a.job).read_bytes()
    if hashlib.sha256(data).hexdigest()!=a.sha256:raise ValueError('server job bytes differ')
    result=run(json.loads(data),a.code_root,a.work_dir,dict(os.environ));Path(a.output).write_bytes(namespace.canonical(result)+b'\n')


if __name__=='__main__':main()

"""Runner-side task-bound artifact bridge. Upload is an explicit caller callback.

The callback gets ONLY (artifact_name, exact_stage_directory) and returns
{'id': positive_int, 'digest': lowercase_sha256}. API token stays on the runner;
the short-lived signed URL goes to the pinned receiver exclusively over stdin.
"""
import base64
from contextlib import contextmanager
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

import artifact_receive as receiver
import namespace
import ssh_chunks
import ssh_transfer

MODULES = ('namespace','ssh_receiver','artifact_receive')
require = receiver.require



class ArtifactCapacity(receiver.Failure):
    def __init__(self, required, available):
        super().__init__('artifact_capacity')
        self.required,self.available=required,available
    def record(self):
        return {**super().record(),'required_batches':self.required,'available_artifacts':self.available}


@receiver.guarded('source')
def plan_batches(plan_path, plan_sha, data_root, context, manifest_sha, provenance_sha, *, max_batch_bytes=receiver.MAX_BATCH):
    raw = ssh_transfer.read(plan_path,2*1024**2)
    require(isinstance(plan_sha,str) and receiver.HEX.fullmatch(plan_sha) and hashlib.sha256(raw).hexdigest() == plan_sha)
    plan = json.loads(raw)
    require(type(plan) is dict and set(plan) == {'schema_version','files'} and type(plan['schema_version']) is int
            and plan['schema_version'] == 1 and type(plan['files']) is list and len(plan['files']) <= 1024)
    namespace.context(context)
    require(all(isinstance(x,str) and receiver.HEX.fullmatch(x) for x in (manifest_sha,provenance_sha)))
    require(type(max_batch_bytes) is int and 1 <= max_batch_bytes <= receiver.MAX_BATCH)
    if not plan['files']:
        return []
    # Reuse existing strict path/whole-file checks, performed before accessing any secrets.
    rows = ssh_transfer.prepare_plan(plan_path,plan_sha,data_root)
    batches, current, size = [], [], 0
    def append():
        batch = dict(schema_version=1,context=dict(context),manifest_sha256=manifest_sha,
                     transfer_plan_sha256=plan_sha,provenance_sha256=provenance_sha,index=len(batches),files=list(current))
        batch['batch_sha256'] = receiver.sha(batch)
        receiver.validate_batch(batch);batches.append(batch)
    for original,row in zip(plan['files'],rows):
        require(0 < row['size'] <= max_batch_bytes)
        if current and (len(current) >= receiver.MAX_FILES or size+row['size'] > max_batch_bytes):
            append();current=[];size=0
        current.append(dict(original));size+=row['size']
    if current:
        append()
    require(len(batches) <= receiver.MAX_BATCHES)
    return batches


def artifact_name(batch):
    receiver.validate_batch(batch)
    context = batch['context']
    return 'cnb-handoff-'+context['run_id']+'.'+str(context['attempt'])+'-'+batch['batch_sha256']


@contextmanager
def stage_batch(batch, data_root, work_root):
    receiver.validate_batch(batch)
    work_root = namespace.unlinked(work_root)
    require(shutil.disk_usage(work_root).free >= sum(row['size'] for row in batch['files'])+receiver.RESERVE)
    with tempfile.TemporaryDirectory(prefix='artifact-stage-',dir=work_root) as temporary:
        stage = Path(temporary)
        for row in batch['files']:
            source = namespace.regular(Path(data_root)/row['path'],receiver.MAX_BATCH)
            require(source.stat().st_size == row['size'] and namespace.sha(source) == row['sha256'])
            target = stage/row['sha256']
            with source.open('rb') as src,target.open('xb') as dst:
                shutil.copyfileobj(src,dst,1024**2)
            require(target.stat().st_size == row['size'] and namespace.sha(target) == row['sha256'])
            target.chmod(0o400)
        yield stage


def request(url, env):
    token = env.get('GH_TOKEN') or env.get('GITHUB_TOKEN')
    require(isinstance(token,str) and token and len(token) <= 16384 and not any(c in token for c in '\r\n\x00'))
    return urllib.request.Request(url,headers={'Accept':'application/vnd.github+json','Authorization':'Bearer '+token,
                                              'X-GitHub-Api-Version':'2022-11-28'})


@receiver.guarded('artifact_identity')
def artifact(batch, uploaded, env, reservation, *, opener=urllib.request.urlopen, redirect=None):
    # Metadata and ZIP readiness share one bounded four-attempt budget.
    for attempt in range(4):
        receiver.validate_batch(batch)
        context = batch['context']
        require(env.get('GITHUB_REPOSITORY') == 'goodrain/rainbond' and env.get('GITHUB_RUN_ID') == context['run_id']
                and env.get('GITHUB_RUN_ATTEMPT') == str(context['attempt']) and env.get('GITHUB_SHA') == context['source'])
        require(type(uploaded) is dict and set(uploaded) == {'id','digest'} and type(uploaded['id']) is int and uploaded['id'] > 0
                and isinstance(uploaded['digest'],str) and receiver.HEX.fullmatch(uploaded['digest']))
        base = 'https://api.github.com/repos/goodrain/rainbond/actions/artifacts/'+str(uploaded['id'])
        # No redirects on authenticated API reads: never forward Authorization to storage.
        opener = opener if opener is not urllib.request.urlopen else urllib.request.build_opener(receiver.NoRedirect()).open
        try:
            with opener(request(base,env),timeout=30) as response:
                raw = response.read(32769);require(len(raw) <= 32768);value=json.loads(raw)
        except urllib.error.HTTPError as response:
            try:
                if response.code != 404 or attempt == 3:
                    raise
            finally:
                response.close()
            time.sleep(2**attempt)
            continue
        require(value['id'] == uploaded['id'] and value['name'] == artifact_name(batch) and value['expired'] is False
                and value['digest'] == 'sha256:'+uploaded['digest'] and value['workflow_run']['id'] == int(context['run_id'])
                and value['workflow_run']['head_sha'] == context['source'] and type(value['size_in_bytes']) is int
                and 0 < value['size_in_bytes'] <= receiver.MAX_ZIP)
        redirect = redirect or urllib.request.build_opener(urllib.request.ProxyHandler({}),receiver.NoRedirect()).open
        issued_at=round(time.time()*1000)
        try:
            response = redirect(request(base+'/zip',env),timeout=30)
        except urllib.error.HTTPError as response:
            try:
                if response.code != 404 or attempt == 3:
                    require(response.code == 302);url=response.headers['Location']
            finally:
                response.close()
            # Only a ZIP404 after all original identity guards may be transient.
            # The next attempt rechecks metadata/context before issuing a fresh URL.
            if response.code == 404:
                time.sleep(2**attempt)
                continue
        else:
            response.close();raise ValueError('artifact redirect required')
        return receiver.validate(dict(schema_version=2,batch=batch,reservation_id=reservation,url=url,url_issued_at_epoch_ms=issued_at,
                                      zip_bytes=value['size_in_bytes'],zip_sha256=uploaded['digest']))


@receiver.guarded('source')
def bootstrap(source_root, pins):
    require(type(pins) is dict and set(pins) == {name+'.py' for name in MODULES})
    sources = {}
    for name in MODULES:
        raw = ssh_transfer.read(Path(source_root)/(name+'.py'),128*1024)
        require(hashlib.sha256(raw).hexdigest() == pins[name+'.py'],'source')
        sources[name]=base64.b64encode(raw).decode()
    return 'SOURCES='+repr(sources)+'\nPINS='+repr(pins)+'''\nimport base64,hashlib,json,sys,types
from pathlib import Path
try:
 for name,value in SOURCES.items():
  raw=base64.b64decode(value,validate=True)
  if hashlib.sha256(raw).hexdigest()!=PINS[name+'.py']:raise ValueError('source')
  module=types.ModuleType(name);module.__file__='<pinned-public-source>';sys.modules[name]=module
  exec(compile(raw,module.__file__,'exec'),module.__dict__)
 raw=sys.stdin.buffer.readline(131073)
 if len(raw)>131072 or not raw.endswith(b'\\n'):raise ValueError('request')
 result=sys.modules['artifact_receive'].receive(json.loads(raw),Path.home()/'cnb-transfer/cache')
 sys.stdout.write(json.dumps(result,sort_keys=True)+'\\n');sys.stdout.flush()
except BaseException as error:
 record=error.record() if hasattr(error,'record') else {'stage':'artifact_handoff_failed','phase':'internal','exit_code':2}
 sys.stdout.write(json.dumps(record)+'\\n');sys.stdout.flush();raise SystemExit(2)from None
'''


@receiver.guarded('receipt')
def check_receipt(result, value):
    batch=value['batch']
    expected={'schema_version','verified','batch_sha256','context','manifest_sha256','transfer_plan_sha256','provenance_sha256',
              'files','zip_sha256','zip_bytes','zip_verified','parallel_ranges','range_attempts','maximum_connections',
              'download_ms','server_wall_ms','signed_url_persisted','range_width_bytes','download_timeout_seconds',
              'url_launch_window_ms','last_request_started_after_issue_ms'}
    require(type(result) is dict and set(result) == expected and result['schema_version'] == 2 and result['verified'] is True
            and result['zip_verified'] is True and result['signed_url_persisted'] is False
            and all(result[k] == batch[k] for k in ('batch_sha256','context','manifest_sha256','transfer_plan_sha256','provenance_sha256'))
            and result['zip_sha256'] == value['zip_sha256'] and result['zip_bytes'] == value['zip_bytes']
            and type(result['files']) is list and len(result['files']) == len(batch['files']))
    for actual,row in zip(result['files'],batch['files']):
        require(type(actual) is dict and set(actual) == {'path','sha256','size','verified','resume_bytes','uploaded_bytes'}
                and all(actual[k] == v for k,v in row.items()) and actual['verified'] is True
                and all(type(actual[k]) is int and 0 <= actual[k] <= row['size'] for k in ('resume_bytes','uploaded_bytes'))
                and actual['resume_bytes']+actual['uploaded_bytes'] == row['size'])
    require(all(type(result[k]) is int and 0 <= result[k] <= 100000000 for k in
                ('parallel_ranges','range_attempts','maximum_connections','download_ms','server_wall_ms','range_width_bytes',
                 'download_timeout_seconds','url_launch_window_ms','last_request_started_after_issue_ms')))
    require(1 <= result['maximum_connections'] <= 32 and 1 <= result['parallel_ranges'] <= result['maximum_connections']
            and result['parallel_ranges'] <= result['range_attempts'] <= 3*result['parallel_ranges'])
    expected_width,expected_ranges=receiver.range_layout(value['zip_bytes'])
    require(result['range_width_bytes'] == expected_width and result['parallel_ranges'] == len(expected_ranges)
            and result['maximum_connections'] == 32,'receipt')
    require(result['download_timeout_seconds'] == receiver.download_timeout(value['zip_bytes'])
            and result['url_launch_window_ms'] == receiver.LAUNCH_WINDOW_MS
            and 0 <= result['last_request_started_after_issue_ms'] < receiver.LAUNCH_WINDOW_MS
            and result['range_width_bytes'] <= 32*1024**2,'receipt')
    return result


def pull(batch, uploaded, env, reservation, source_root, pins):
    source = bootstrap(source_root,pins)
    with ssh_transfer.connection(env) as (credentials,endpoint,known,child):
        value = artifact(batch,uploaded,env,reservation)
        raw = namespace.canonical(value)+b'\n';require(len(raw) <= 131072)
        process = subprocess.Popen(ssh_transfer.command(credentials,endpoint,known,source),
                                   stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                                   env=child,start_new_session=True,bufsize=0)
        try:
            result = ssh_chunks.Channel(process,max_frame=131072).request(value,timeout=receiver.download_timeout(value['zip_bytes'])+60)
            process.stdin.close();code=process.wait(timeout=10)
            if set(result) == {'stage','phase','exit_code'} and result['stage'] == 'artifact_handoff_failed' and result['exit_code'] == 2 and result['phase'] in receiver.PHASES:
                raise receiver.Failure(result['phase'])
            require(code == 0,'receipt')
            require(process.stdout.read(131073) in (None,b''))
        finally:
            if process.poll() is None:
                ssh_transfer.stop(process)
            if not process.stdin.closed:process.stdin.close()
            if not process.stdout.closed:process.stdout.close()
    return check_receipt(result,value)


def transfer(plan_path, plan_sha, data_root, environment, *, context, manifest_sha256, provenance_sha256,
             reservation, budget, source_root, pins, upload, work_root, receipt_dir=None, summary=None,
             max_artifacts=498,total_timeout_seconds=21600):
    started=time.monotonic()
    require(type(max_artifacts) is int and 0 <= max_artifacts <= 498
            and type(total_timeout_seconds) is int and 1 <= total_timeout_seconds <= 21600,'budget')
    batches = plan_batches(plan_path,plan_sha,data_root,context,manifest_sha256,provenance_sha256)
    if len(batches) > max_artifacts:
        raise ArtifactCapacity(len(batches),max_artifacts)
    require(callable(upload) and isinstance(reservation,str) and receiver.HEX.fullmatch(reservation))
    all_files={row['sha256']:row['size'] for batch in batches for row in batch['files']}
    require(type(budget) is dict and budget.get('reservation_id') == reservation and budget.get('files') == all_files)
    require(all(type(budget.get(k)) is int and budget[k] >= 0 for k in
                ('available_bytes','required_transfer_live_bytes','required_package_live_bytes')))
    overhead = max((sum(r['size'] for r in b['files'])+128*1024 for b in batches),default=0)
    require(budget['available_bytes'] >= max(budget['required_transfer_live_bytes']+overhead,budget['required_package_live_bytes']),'budget')
    bootstrap(source_root,pins)  # Verify exact added sources before upload or introducing credentials.
    results=[]
    for batch in batches:
        maximum_batch_seconds=600+receiver.download_timeout(min(receiver.MAX_ZIP,sum(r['size'] for r in batch['files'])+128*1024))+120
        require(time.monotonic()-started+maximum_batch_seconds <= total_timeout_seconds,'deadline')
        # At most one public batch is staged and one signed URL is live at a time.
        with stage_batch(batch,data_root,work_root) as stage:
            uploaded=upload(artifact_name(batch),stage)
            result=pull(batch,uploaded,environment,reservation,source_root,pins)
        results.append(result)
        if receipt_dir is not None:
            emit_receipt(Path(receipt_dir)/(batch['batch_sha256']+'.json'),result,summary)
    files=[row for result in results for row in result['files']]
    return dict(schema_version=2,verified=True,plan_sha256=plan_sha,batches=results,files=files,
                uploaded_bytes=sum(row['uploaded_bytes'] for row in files),reused_prefix_bytes=sum(row['resume_bytes'] for row in files))


def emit_receipt(path, result, summary=None):
    path=namespace.unlinked(path);require(not path.exists())
    raw=namespace.canonical(result)+b'\n'
    with path.open('xb') as stream:
        stream.write(raw);stream.flush();os.fsync(stream.fileno())
    path.chmod(0o400)
    if summary:
        # Protect numeric evidence against GitHub masking short numeric port Secrets.
        encoded=gzip.compress(raw,mtime=0).hex().translate(str.maketrans('0123456789abcdef','ABCDEFGHIJKLMNOP'))
        with open(summary,'a') as stream:
            stream.write('CNB-HANDOFF-GZIP-AP\n\n```text\n'+encoded+'\n```\n')

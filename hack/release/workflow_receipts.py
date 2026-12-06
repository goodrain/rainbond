"""Read exact returned workflow runs and bounded, original Artifact metadata."""
import hashlib
import io
import json
import re
import stat
import time
from urllib.parse import urlsplit
import zipfile

from dev_build_proof import canonical, require, sha

REPOSITORY='goodrain/rainbond'
MAX_INPUT=60*1024
MAX_ZIP=64*1024**2
MAX_META=4*1024**2


def workflow_path(workflow):
    require(isinstance(workflow,str)and re.fullmatch(r'[A-Za-z0-9_.-]+\.ya?ml',workflow),'invalid fixed workflow name')
    return '.github/workflows/'+workflow


def dispatch(workflow,inputs,api,source_sha=None):
    path=workflow_path(workflow)
    require(isinstance(inputs,dict)and len(canonical(inputs))<=MAX_INPUT,'workflow inputs exceed60KiB')
    registered=api('GET','repos/'+REPOSITORY+'/actions/workflows/'+workflow,None)
    require(registered.get('path')==path and registered.get('state')=='active','fixed workflow is not installed/active')
    if source_sha is not None:
        require(isinstance(source_sha,str)and re.fullmatch('[a-f0-9]{40}',source_sha)is not None
                and api('GET','repos/'+REPOSITORY+'/commits/main',None).get('sha')==source_sha,
                'reviewed preparation source is no longer main; rerun the current caller')
    response=api('POST','repos/'+REPOSITORY+'/actions/workflows/'+workflow+'/dispatches',
                 {'ref':'main','inputs':inputs,'return_run_details':True})
    run_id=response.get('workflow_run_id')
    require(type(run_id)is int and run_id>0,'actual dispatch run ID missing; no latest-run guess or blind redispatch')
    return {'repository':REPOSITORY,'workflow':workflow,'run_id':run_id,'attempt':1}


def metadata(raw,filename):
    require(isinstance(raw,bytes)and 0<len(raw)<=MAX_ZIP,'result Artifact ZIP exceeds bound')
    require(isinstance(filename,str)and filename and not filename.startswith('/')and '\\'not in filename
            and all(p not in('','..','.')for p in filename.split('/')),'unsafe metadata filename')
    with zipfile.ZipFile(io.BytesIO(raw))as archive:
        entries=archive.infolist();names=set()
        require(0<len(entries)<=4096 and sum(x.file_size for x in entries)<=MAX_ZIP,'result Artifact contents exceed bound')
        for item in entries:
            name=item.filename[:-1]if item.is_dir()else item.filename
            require(name and not name.startswith('/')and '\\'not in name and
                    all(p not in('','..','.')for p in name.split('/'))and
                    item.filename not in names and not stat.S_ISLNK(item.external_attr>>16),'unsafe result Artifact member')
            names.add(item.filename)
        item=archive.getinfo(filename)
        require(not item.is_dir()and 0<item.file_size<=MAX_META,'metadata file exceeds bound')
        body=archive.read(item)
    require(len(body)==item.file_size,'original metadata size differs')
    value=json.loads(body);require(isinstance(value,dict),'result metadata must be an object')
    return value,body


def result(receipt,workflow,source_sha,artifact_pattern,filename,resolver,*,wait_seconds=7200,clock=None,pause=None):
    require(receipt.get('repository')==REPOSITORY and receipt.get('workflow')==workflow
            and type(receipt.get('run_id'))is int and receipt['run_id']>0 and receipt.get('attempt')==1,'dispatch identity differs')
    require(isinstance(source_sha,str)and re.fullmatch('[a-f0-9]{40}',source_sha)is not None,'fixed workflow source SHA required')
    clock=clock or time.monotonic;pause=pause or time.sleep;started=clock()
    base='/repos/'+REPOSITORY+'/actions/runs/'+str(receipt['run_id'])
    while True:
        run=resolver.api(base+'/attempts/'+str(receipt['attempt']))
        require(run.get('id')==receipt['run_id']and run.get('run_attempt')==receipt['attempt']
                and run.get('head_sha')==source_sha and run.get('path','').split('@')[0]==workflow_path(workflow)
                and run.get('event')=='workflow_dispatch'and run.get('head_branch')=='main'
                and run.get('repository',{}).get('full_name')==REPOSITORY,'original workflow source/run/attempt differs')
        if run.get('status')=='completed':
            require(run.get('conclusion')=='success','original preparation/continuation workflow did not succeed')
            break
        require(run.get('status')in('queued','in_progress','waiting','requested','pending')
                and run.get('conclusion')is None and clock()-started<wait_seconds,'workflow still pending or invalid; no Ready result')
        pause(min(15,max(0,wait_seconds-(clock()-started))))
    name=artifact_pattern.format(run_id=receipt['run_id'],attempt=receipt['attempt'])
    artifacts=[]
    for page in range(1,11):
        rows=resolver.api(base+'/artifacts?per_page=100&page='+str(page)).get('artifacts')
        require(isinstance(rows,list)and len(artifacts)+len(rows)<=1000,'invalid actual run Artifact response')
        artifacts+=rows
        if len(rows)<100:break
    matches=[item for item in artifacts if item.get('name')==name]
    require(len(matches)==1,'one exact original result Artifact required')
    item=matches[0];checksum=item.get('digest','')
    require(type(item.get('id'))is int and item['id']>0 and item.get('expired')is False
            and item.get('workflow_run',{}).get('id')==receipt['run_id']
            and item['workflow_run'].get('head_sha')==source_sha and
            type(item.get('size_in_bytes'))is int and 0<item['size_in_bytes']<=MAX_ZIP
            and re.fullmatch('sha256:[a-f0-9]{64}',checksum)is not None,'original result Artifact identity differs')
    redirect=resolver.api('/repos/'+REPOSITORY+'/actions/artifacts/'+str(item['id'])+'/zip')['redirect']
    url=urlsplit(redirect);host=url.hostname or ''
    require(url.scheme=='https'and url.port in(None,443)and not url.username and not url.password
            and not url.fragment and host.endswith(('.blob.core.windows.net','.actions.githubusercontent.com','.githubusercontent.com')),
            'result Artifact storage origin differs')
    raw=resolver.public(redirect,item['size_in_bytes'])
    require(len(raw)==item['size_in_bytes']and 'sha256:'+sha(raw)==checksum,'original result ZIP digest or size differs')
    value,body=metadata(raw,filename)
    ref={'kind':'github_artifact','repository':REPOSITORY,'run_id':receipt['run_id'],'attempt':receipt['attempt'],
         'artifact_id':item['id'],'name':name,'file':filename,'sha256':sha(body),'size':len(body)}
    return value,ref

#!/usr/bin/env python3
"""Capture original nested source archives once per intent, without changing provider."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request

from dev_build_proof import canonical,digest,read_source,require,sha
from release_build_proof import encode,decode,load,write
from offline_source_rules import capture as capture_fixed_sources

MAX_ARCHIVE=100*1024*1024
GITEE='https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz'
# Same-host anonymous comparisons: the installer curl agent returns the archive;
# Python-urllib receives an HTML download page from this exact Gitee endpoint.
GITEE_USER_AGENT='curl/8.7.1'


def installer_url(script):
    rows=re.findall(rb'^GITEE_URL=([^\r\n]+)$',script,re.M)
    require(len(rows)==1,'tracked Gitee installer origin is missing or ambiguous')
    value=rows[0].decode().strip().strip('"\'')
    require(value==GITEE,'unreviewed SDK provider change')
    return value


def archive_identity(path):
    path=Path(path);require(path.is_file() and not path.is_symlink() and 0<path.stat().st_size<=MAX_ARCHIVE,'invalid source archive')
    count=0;total=0;tops=set();names=set()
    with tarfile.open(path,'r:gz')as archive:
        commit=archive.pax_headers.get('comment')
        for member in archive:
            name=PurePosixPath(member.name)
            require(not name.is_absolute() and '..'not in name.parts and '\\'not in member.name and bool(name.parts) and
                (member.isfile()or member.isdir()) and member.name not in names,'unsafe original source archive')
            tops.add(name.parts[0]);names.add(member.name);count+=1;total+=member.size
            require(count<=100000 and total<=1024*1024*1024,'source archive exceeds content bounds')
    require(len(tops)==1 and count>0,'source archive must have one original root')
    return {'sha256':sha(path.read_bytes()),'bytes':path.stat().st_size,
        'origin_commit':commit if isinstance(commit,str)and re.fullmatch('[a-f0-9]{40}',commit)else None,
        'commit_evidence':'archive-global-pax-comment'if isinstance(commit,str)and re.fullmatch('[a-f0-9]{40}',commit)else None}


class SourceRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,request,fp,code,message,headers,url):
        parsed=urllib.parse.urlparse(url)
        allowed=parsed.hostname in ('gitee.com','codeload.github.com')or bool(parsed.hostname and parsed.hostname.endswith(('.gitee.com','.giteeusercontent.com','.gitee.net')))
        require(parsed.scheme=='https'and not parsed.username and not parsed.password and allowed,'source redirect is outside approved provider')
        return super().redirect_request(request,fp,code,message,headers,url)


def download(url,path):
    require(url==GITEE or re.fullmatch('https://codeload.github.com/goodrain/rainbond-chart/tar.gz/[a-f0-9]{40}',url),'source URL changed')
    request=urllib.request.Request(url,headers={'User-Agent':GITEE_USER_AGENT})if url==GITEE else url
    total=0
    try:
        with urllib.request.build_opener(SourceRedirect).open(request,timeout=120)as response,Path(path).open('xb')as target:
            while True:
                data=response.read(min(1024*1024,MAX_ARCHIVE+1-total))
                if not data:break
                total+=len(data);require(total<=MAX_ARCHIVE,'source archive exceeds compressed bound');target.write(data)
    except BaseException:
        Path(path).unlink(missing_ok=True);raise


def reviewed_environment(state,environment=None):
    environment=dict(os.environ if environment is None else environment)
    pins=state.get('reviewed_private_sources',{})
    require(isinstance(pins,dict),'original reviewed private source pins required')
    reviewed=digest(pins.get('roi_source_sha'),40)
    require(environment.get('REVIEWED_ROI_SOURCE_SHA')in(None,'',reviewed),
        'ROI environment source differs from the original reviewed intent')
    environment['REVIEWED_ROI_SOURCE_SHA']=reviewed
    return environment


def verify_reviewed_roi(sources,environment):
    require(isinstance(sources,dict),'original fixed source capture required')
    roi=sources.get('roi_source',{})
    require(isinstance(roi,dict)and roi.get('repository')=='goodrain/roi'
        and roi.get('commit')==environment['REVIEWED_ROI_SOURCE_SHA'],
        'captured ROI source differs from the original reviewed intent')


def capture(state,directory,read=None,api=None,fetch=None):
    read=read or read_source;fetch=fetch or download
    require(state.get('sources')and state.get('e2e')is not None,'nested input capture follows exact E2E/source binding')
    environment=reviewed_environment(state)
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    source=state['sources']['console'];dockerfile=read('goodrain/rainbond-console','Dockerfile',source)
    installer=read('goodrain/rainbond-console','scripts/install_openapi_client.sh',source);url=installer_url(installer)
    require(b'git clone --depth=1 -b main https://github.com/goodrain/rainbond-chart'in dockerfile,'tracked nested chart recipe changed')
    commit=digest(api('repos/goodrain/rainbond-chart/commits/main')['sha'],40)
    chart_url='https://codeload.github.com/goodrain/rainbond-chart/tar.gz/'+commit
    materials={}
    for name,origin in [('chart.tar.gz',chart_url),('openapi-client.tar.gz',url)]:
        path=directory/name;fetch(origin,path);row=archive_identity(path)
        if name=='chart.tar.gz':
            require(row['origin_commit']in(None,commit),'chart archive declares another origin commit')
            row.update(origin_commit=commit,commit_evidence='exact-GitHub-commit-download')
        materials[name]=dict(row,file=name,source_uri=origin,provider='github'if name=='chart.tar.gz'else'gitee')
    fixed_sources=capture_fixed_sources(api,environment=environment)
    verify_reviewed_roi(fixed_sources,environment)
    value={'schema_version':1,'kind':'release-source-assets','intent_id':state['id'],'online_manifest_sha256':state['candidate']['manifest_sha256'],
        'lock_sha256':state['lock']['sha256'],'console_source_commit':source,'console_dockerfile_sha256':sha(dockerfile),
        'console_installer_sha256':sha(installer),'materials':materials,'gitee_is_not_claimed_as_github_commit':True,
        'offline_sources':fixed_sources}
    write(directory/'source-assets.json',value);return value


def materialize(directory,descriptor,context_root):
    require(descriptor.get('schema_version')==1 and set(descriptor.get('materials',{}))=={'chart.tar.gz','openapi-client.tar.gz'},'source material set differs')
    destination=Path(context_root)/'.release-inputs';destination.mkdir(exist_ok=True)
    require(not destination.is_symlink()and destination.is_dir(),'unsafe source material destination')
    for name,row in descriptor['materials'].items():
        require(row.get('file')==name,'source filename differs')
        path=Path(directory)/name;actual=archive_identity(path)
        require(actual['sha256']==row['sha256']and actual['bytes']==row['bytes'],'preserved original source bytes differ')
        target=destination/name;require(not target.is_symlink(),'linked source material target')
        shutil.copyfile(path,target)


def replay_capture(pending,directory,fetch=None):
    fetch=fetch or download
    """A failed Artifact upload never causes a new branch/source selection."""
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    descriptor=pending['descriptor']
    require(sha(canonical(descriptor))==pending['descriptor_sha256'],'original pending source descriptor differs')
    for name,row in descriptor['materials'].items():
        require(name in ('chart.tar.gz','openapi-client.tar.gz')and row.get('file')==name,'invalid original pending source path')
        target=directory/name;fetch(row['source_uri'],target);actual=archive_identity(target)
        require(actual['sha256']==row['sha256']and actual['bytes']==row['bytes'],'mutable source changed since original capture; refusing reselection')
    write(directory/'source-assets.json',descriptor)
    return descriptor


def restore(reference,directory,api,run=None):
    run=run or subprocess.run
    require(reference.get('schema_version')==1 and reference.get('repository')=='goodrain/rainbond'and
        type(reference.get('artifact_id'))is int and reference['artifact_id']>0 and re.fullmatch('[1-9][0-9]*',reference.get('run_id','')),
        'invalid original source asset reference')
    digest(reference.get('descriptor_sha256'))
    artifact=api('GET','repos/goodrain/rainbond/actions/artifacts/'+str(reference['artifact_id']))
    require(artifact.get('name')==reference['artifact_name']and artifact.get('expired')is False and
        artifact.get('workflow_run',{}).get('id')==int(reference['run_id'])and
        artifact['workflow_run'].get('head_sha')==reference['workflow_source']and
        artifact.get('digest','').removeprefix('sha256:')==reference['artifact_digest'].removeprefix('sha256:'),'original source Artifact identity differs')
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    result=run(['gh','run','download',reference['run_id'],'--repo','goodrain/rainbond','--name',reference['artifact_name'],'--dir',str(directory)],
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=180)
    require(result.returncode==0,'original source Artifact unavailable; never refetch mutable inputs')
    descriptor=load(directory/'source-assets.json');require(sha((directory/'source-assets.json').read_bytes())==reference['descriptor_sha256'],'original source descriptor bytes differ')
    for name,row in descriptor['materials'].items():
        require(name in ('chart.tar.gz','openapi-client.tar.gz')and row.get('file')==name,'unsafe source asset path')
        actual=archive_identity(directory/name);require(actual['sha256']==row['sha256']and actual['bytes']==row['bytes'],'original source archive differs')
    return descriptor


def journal(version):
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
    import release_entry
    import release_intent
    api=release_entry.API(os.environ.get('GH_TOKEN'))
    identity=release_intent.create(version,os.environ['GITHUB_REPOSITORY'],os.environ['GITHUB_RUN_ID'])['id']
    return release_entry.Journal(api,os.environ['GITHUB_REPOSITORY'],identity),api


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=('prepare','bind','restore'))
    parser.add_argument('--version');parser.add_argument('--context');parser.add_argument('--output',required=True);args=parser.parse_args();env=os.environ
    if args.command=='restore':
        context=load(args.context);sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
        import release_entry
        restore(context['source_assets'],args.output,release_entry.API(env.get('GH_TOKEN')));return
    store,api=journal(args.version);previous=store.load();require(previous is not None,'original release intent missing');state=previous['state']
    require(env.get('CONTINUATION_ID')==state['id'],'nested source capture must resume the original release intent')
    env=reviewed_environment(state,env)
    if args.command=='prepare':
        if state.get('release_source_assets'):
            reference=state['release_source_assets'];verify_reviewed_roi(reference.get('offline_sources'),env)
            descriptor=restore(reference,args.output,api);verify_reviewed_roi(descriptor.get('offline_sources'),env);reused=True
        else:
            pending=state.get('release_source_assets_pending')
            if pending:
                verify_reviewed_roi(pending.get('descriptor',{}).get('offline_sources'),env)
                replay_capture(pending,args.output)
            else:
                import offline_inputs
                source_api=offline_inputs.Resolver(Path(args.output)/'source-api',env)
                descriptor=capture(state,args.output,api=lambda path:source_api.api('/'+path))
                state['release_source_assets_pending']={'descriptor':descriptor,'descriptor_sha256':sha(canonical(descriptor)),
                    'capture_run_id':env['GITHUB_RUN_ID'],'capture_attempt':int(env['GITHUB_RUN_ATTEMPT'])}
                store.save(state,previous['files'],expected=previous['revision'])
            reference=None;reused=False
        with open(env['GITHUB_OUTPUT'],'a')as stream:
            stream.write('reused='+str(reused).lower()+'\n')
            if reference:stream.write('source_assets_ref_ap='+encode(reference)+'\n')
    else:
        descriptor=load(Path(args.output)/'source-assets.json')
        verify_reviewed_roi(descriptor.get('offline_sources'),env)
        require(descriptor['intent_id']==state['id']and descriptor['online_manifest_sha256']==state['candidate']['manifest_sha256']and
            descriptor['lock_sha256']==state['lock']['sha256'],'source asset capture belongs to another original intent')
        reference={'schema_version':1,'repository':env['GITHUB_REPOSITORY'],'run_id':env['GITHUB_RUN_ID'],
            'capture_attempt':int(env['GITHUB_RUN_ATTEMPT']),'workflow_source':env.get('GITHUB_WORKFLOW_SHA')or env['GITHUB_SHA'],
            'artifact_id':int(env['SOURCE_ARTIFACT_ID']),'artifact_digest':env['SOURCE_ARTIFACT_DIGEST'],
            'artifact_name':env['SOURCE_ARTIFACT_NAME'],'descriptor_sha256':sha((Path(args.output)/'source-assets.json').read_bytes()),
            'offline_sources':descriptor['offline_sources']}
        require(reference['artifact_id']>0 and re.fullmatch('(?:sha256:)?[a-f0-9]{64}',reference['artifact_digest']),'actual source Artifact upload proof missing')
        pending=state.get('release_source_assets_pending');require(pending and pending['descriptor_sha256']==reference['descriptor_sha256'],'original source capture was not pinned before upload')
        artifact=api('GET','repos/goodrain/rainbond/actions/artifacts/'+str(reference['artifact_id']))
        require(artifact.get('name')==reference['artifact_name']and artifact.get('expired')is False and
            artifact.get('workflow_run',{}).get('id')==int(reference['run_id'])and
            artifact['workflow_run'].get('head_sha')==reference['workflow_source']and
            artifact.get('digest','').removeprefix('sha256:')==reference['artifact_digest'].removeprefix('sha256:'),'actual captured source Artifact identity differs')
        require(state.get('release_source_assets')in(None,reference),'original nested source selection is immutable')
        state['release_source_assets']=reference;store.save(state,previous['files'],expected=previous['revision'])
        with open(env['GITHUB_OUTPUT'],'a')as stream:stream.write('source_assets_ref_ap='+encode(reference)+'\n')


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,KeyError,subprocess.SubprocessError)as error:
        raise SystemExit('release source assets rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

#!/usr/bin/env python3
"""Bounded anonymous OCI reads and approved CNB platform-tag publication.

Pair policy and content validation belong to cnb_image_pair. This transport
never executes an image or reads a filesystem layer. Copy and credential use
are invoked only after that module has checked all target conflicts.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import cnb_image_pair as pair

HERE=Path(__file__).resolve().parent
CNB=HERE.parent/'cnb-release'
sys.path.append(str(CNB))
import registry_auth

MAX_METADATA=16*1024**2
MAX_ERROR=128*1024
DOMESTIC='registry.cn-hangzhou.aliyuncs.com/goodrain'
NAME=r'[a-z0-9]+(?:[._-][a-z0-9]+)*'
REFERENCE=re.compile(r'(?P<host>[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?)/(?P<repository>'+NAME+r'(?:/'+NAME+r')*)(?:(?P<tag>:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}))?(?P<digest>@sha256:[a-f0-9]{64})?\Z')
RELEASE=re.compile(r'v[0-9]+\.[0-9]+\.[0-9]+-release\Z')
MISSING_CODES={'MANIFEST_UNKNOWN','NAME_UNKNOWN'}
ERROR_CODES=MISSING_CODES|{'UNAUTHORIZED','DENIED','TOOMANYREQUESTS','BLOB_UNKNOWN','BLOB_UPLOAD_INVALID','BLOB_UPLOAD_UNKNOWN','DIGEST_INVALID','MANIFEST_BLOB_UNKNOWN','MANIFEST_INVALID','MANIFEST_UNVERIFIED','NAME_INVALID','SIZE_INVALID','TAG_INVALID','UNKNOWN','UNSUPPORTED','UNAVAILABLE'}


def require(value,message):
    if not value:raise ValueError(message)


def sha(raw):return hashlib.sha256(raw).hexdigest()


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def reference(value,*,pinned=False):
    match=REFERENCE.fullmatch(value)if isinstance(value,str)else None
    require(match is not None and(match['tag']or match['digest'])and(not pinned or match['digest']),
            'explicit OCI tag or SHA256 reference required')
    host=match['host']
    if ':'in host:require(1<=int(host.rsplit(':',1)[1])<=65535,'invalid registry port')
    return match


def regular(path,limit=MAX_METADATA):
    path=Path(path).absolute()
    require(not any(p.is_symlink()for p in(path,*path.parents))and path.is_file()
            and path.stat().st_nlink==1 and 0<path.stat().st_size<=limit,'bounded independent regular metadata file required')
    return path


def _pairs(rows):
    result={}
    for key,value in rows:
        require(key not in result,'duplicate metadata JSON fields rejected');result[key]=value
    return result


def read_metadata(path):
    try:
        raw=regular(path).read_bytes()
        value=json.loads(raw,object_pairs_hook=_pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError('non-finite metadata rejected')))
        require(isinstance(value,dict),'metadata JSON object required')
        return value,raw
    except (OSError,UnicodeError,json.JSONDecodeError):
        raise ValueError('original metadata missing or invalid; raw diagnostics withheld')from None


def write_metadata(path,value):
    path=Path(path).absolute();require(not any(p.is_symlink()for p in(path,*path.parents))and path.parent.is_dir(),'independent public metadata output required')
    raw=canonical(value)+b'\n';require(len(raw)<=MAX_METADATA,'public receipt exceeds metadata bound')
    if path.exists():require(regular(path).read_bytes()==raw,'refusing to overwrite different original public metadata')
    else:
        with path.open('xb')as output:output.write(raw)
    return value


def new_output(path):
    path=Path(path).absolute()
    require(not any(p.is_symlink()for p in(path,*path.parents))and path.parent.is_dir()and not path.exists(),
            'new independent public output path required before publication')
    return path


def _safe_environment(environment,home,config):
    value={key:environment[key]for key in('PATH','LANG','LC_ALL')if key in environment}
    value.update(HOME=str(home),DOCKER_CONFIG=str(config),LC_ALL='C')
    return value


def _tool(name,environment):
    path=shutil.which(name,path=environment.get('PATH'))
    require(path is not None,'required registry client unavailable')
    result=regular(path,256*1024**2);require(os.access(result,os.X_OK),'executable registry client required');return str(result)


def _command(arguments,environment,limit=MAX_METADATA,timeout=120):
    process=None;selector=None
    try:
        process=subprocess.Popen([str(v)for v in arguments],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                                 env=environment,start_new_session=True,bufsize=0)
        selector=selectors.DefaultSelector();streams={}
        for stream,name in((process.stdout,'stdout'),(process.stderr,'stderr')):
            os.set_blocking(stream.fileno(),False);selector.register(stream,selectors.EVENT_READ,name);streams[name]=bytearray()
        start=time.monotonic()
        while selector.get_map():
            require(time.monotonic()-start<timeout,'registry command timed out; raw diagnostics withheld')
            for event,_ in selector.select(.05):
                part=os.read(event.fd,65536)
                if not part:selector.unregister(event.fileobj);continue
                body=streams[event.data];body.extend(part)
                require(len(body)<=(limit if event.data=='stdout'else MAX_ERROR),'registry command output exceeded bound; raw diagnostics withheld')
        status=process.wait(timeout=max(.05,timeout-(time.monotonic()-start)))
        return subprocess.CompletedProcess(arguments,status,bytes(streams['stdout']),bytes(streams['stderr']))
    except (OSError,subprocess.SubprocessError):
        raise ValueError('registry command unavailable; raw diagnostics withheld')from None
    finally:
        if selector is not None:selector.close()
        if process is not None:
            if process.poll()is None:
                try:os.killpg(process.pid,signal.SIGKILL)
                except ProcessLookupError:pass
            process.wait(timeout=5)
            process.stdout.close();process.stderr.close()


def _codes(raw):
    text=raw.decode('utf-8','replace')
    return {value for value in re.findall(r'\b[A-Z][A-Z_]+\b',text)if value in ERROR_CODES}|set(re.findall(r'\b([A-Z][A-Z_]{2,80}):',text))


def _missing(raw,requested,*,verbose=False):
    codes=_codes(raw)
    if not codes or not codes<=MISSING_CODES:return False
    text=raw.decode('utf-8','replace')
    if verbose:
        wanted=reference(requested);hosts={wanted['host']}
        if wanted['host']in registry_auth.DOCKER_HUB_HOSTS:hosts|={'registry-1.docker.io','index.docker.io','docker.io'}
        suffix=(wanted['digest'][1:]if wanted['digest']else wanted['tag'][1:])
        path='/v2/'+wanted['repository']+'/manifests/'+suffix;statuses=[]
        for code,url in re.findall(r'<-- ([1-5][0-9]{2}) (https://\S+) \(',text):
            parsed=urlsplit(url)
            if parsed.netloc in hosts and parsed.path==path and not parsed.query:statuses.append(code)
        return bool(statuses)and set(statuses)=={'404'}
    statuses=re.findall(r'(?i)(?:HTTP/[0-9](?:\.[0-9])?\s+|status(?:\s+code)?\s*[:=]?\s+)([1-5][0-9]{2})\b',text)
    return bool(statuses)and set(statuses)=={'404'}


class RegistryReader:
    def __init__(self,environment=None,*,max_metadata_bytes=MAX_METADATA,timeout=120):
        require(type(max_metadata_bytes)is int and 0<max_metadata_bytes<=MAX_METADATA and 0<timeout<=900,'bounded metadata transport limits required')
        self.original=dict(os.environ)if environment is None else dict(environment)
        self.max_metadata_bytes=max_metadata_bytes;self.timeout=timeout;self.directory=None

    def __enter__(self):
        self.directory=Path(tempfile.mkdtemp(prefix='cnb-release-registry-',dir='/private/tmp'if Path('/private/tmp').is_dir()else None)).resolve()
        try:
            self.anonymous=self.directory/'anonymous';self.anonymous.mkdir(mode=0o700)
            (self.anonymous/'config.json').write_bytes(b'{"auths":{},"proxies":{}}\n')
            self.home=self.directory/'home';self.home.mkdir(mode=0o700)
            self.env=_safe_environment(self.original,self.home,self.anonymous);self.crane=_tool('crane',self.env)
            return self
        except BaseException:
            shutil.rmtree(self.directory);raise

    def __exit__(self,*_):shutil.rmtree(self.directory)

    def get_manifest(self,value,missing=False):
        reference(value)
        result=_command([self.crane,'manifest','--',value],self.env,self.max_metadata_bytes,self.timeout)
        if result.returncode==0:
            require(result.stdout,'empty original registry manifest');return result.stdout
        if missing and _missing(result.stderr,value):return None
        # Crane's typed OCI diagnostic omits HTTP status. Probe only that target
        # with bounded private debug output, never Builder latest normal reads.
        if missing and _codes(result.stderr)and _codes(result.stderr)<=MISSING_CODES:
            probe=_command([self.crane,'manifest','--verbose','--',value],self.env,self.max_metadata_bytes,self.timeout)
            if probe.returncode==0:
                require(probe.stdout,'empty original registry manifest');return probe.stdout
            if _missing(probe.stderr,value,verbose=True):return None
        raise ValueError('registry manifest read failed; raw diagnostics withheld')

    def get_blob(self,value):
        reference(value,pinned=True)
        result=_command([self.crane,'blob','--',value],self.env,self.max_metadata_bytes,self.timeout)
        require(result.returncode==0 and result.stdout,'registry config read failed; raw diagnostics withheld');return result.stdout


def publication_credentials(lock,environment):
    # This publication phase writes only the canonical domestic registry.
    # Generic CNB and Docker Hub pairs may name another host and never fall back.
    domestic={'CNB_REGISTRY_USERNAME':environment.get('DOMESTIC_DOCKER_USERNAME',''),
              'CNB_REGISTRY_PASSWORD':environment.get('DOMESTIC_DOCKER_PASSWORD','')}
    registry_auth.credentials(DOMESTIC,domestic)
    require(all(isinstance(v,str)and 0<len(v)<=8192 and not any(c in v for c in('\x00','\r','\n'))for v in domestic.values()),
            'complete single-line domestic publication credential pair required')
    return [(DOMESTIC,domestic)]


class RegistryPublisher:
    def __init__(self,reader,lock,environment):self.reader=reader;self.lock=lock;self.environment=environment;self.authenticated=False

    def authenticate(self):
        selected=publication_credentials(self.lock,self.environment)
        self.directory=self.reader.directory/'authenticated';self.directory.mkdir(mode=0o700)
        (self.directory/'config.json').write_bytes(b'{"auths":{},"proxies":{}}\n')
        environment=_safe_environment(self.environment,self.reader.home,self.directory)
        for index,(namespace,values)in enumerate(selected):
            lock=self.reader.directory/('login-namespace-'+str(index)+'.json');lock.write_bytes(canonical({'registry':namespace}));lock.chmod(0o600)
            auth_env={**environment,**values}
            result=_command([sys.executable,str(CNB/'registry_auth.py'),'--lock',str(lock),'--clients','docker'],auth_env,4096,120)
            require(result.returncode==0,'registry authentication failed; raw diagnostics withheld')
        self.env=environment;self.authenticated=True

    def copy(self,source,target):
        require(self.authenticated,'registry copy requires completed preflight and authentication')
        source_parsed=reference(source,pinned=True);parsed=reference(target)
        prefix=parsed['host']+'/'+parsed['repository'].rsplit('/',1)[0]
        require(source_parsed['host']==parsed['host'] and source_parsed['repository']==parsed['repository']
                and not source_parsed['tag'] and prefix==DOMESTIC and parsed['repository'].rsplit('/',1)[-1]in
                ('ubuntu-noble-builder','ubuntu-noble-run','builder-jammy-full','run-jammy-full')
                and parsed['tag']and RELEASE.fullmatch(parsed['tag'][1:])and not parsed['digest'],
                'only canonical platform-version CNB targets may be written')
        result=_command([self.reader.crane,'copy','--',source,target],self.env,4096,10800)
        require(result.returncode==0,'registry image copy failed; raw diagnostics withheld')


def _inputs(tag,manifest_path,lock_path):
    require(isinstance(tag,str)and RELEASE.fullmatch(tag),'full platform release version required')
    manifest,raw=read_metadata(manifest_path);lock,lock_raw=read_metadata(lock_path)
    require(manifest.get('lock_sha256')==sha(lock_raw),'original manifest/lock byte binding differs')
    return manifest,sha(raw),sha(lock_raw),lock


def capture_selection(tag,manifest_path,lock_path,output_path,env=None):
    output_path=new_output(output_path)
    manifest,manifest_sha,lock_sha,_=_inputs(tag,manifest_path,lock_path)
    with RegistryReader(env)as reader:value=pair.capture(tag,manifest,manifest_sha,lock_sha,reader)
    return write_metadata(output_path,value)


def verify_selection(tag,manifest_path,lock_path,selection_path,env=None,*,published=False):
    manifest,manifest_sha,lock_sha,_=_inputs(tag,manifest_path,lock_path);value,_=read_metadata(selection_path)
    require(value.get('platform_version')==tag,'selection platform version differs from the requested full tag')
    with RegistryReader(env)as reader:
        pair.validate(value,manifest,manifest_sha,lock_sha,reader)
        if published:pair.verify_targets(value,reader)
    return value


def publish_selection(tag,manifest_path,lock_path,selection_path,output_path,env=None):
    output_path=new_output(output_path)
    environment=dict(os.environ)if env is None else dict(env)
    manifest,manifest_sha,lock_sha,lock=_inputs(tag,manifest_path,lock_path);selection,_=read_metadata(selection_path)
    require(selection.get('platform_version')==tag,'selection platform version differs from the requested full tag')
    with RegistryReader(environment)as reader:
        publisher=RegistryPublisher(reader,lock,environment)
        result=pair.publish(selection,manifest,manifest_sha,lock_sha,reader,publisher.copy,publisher.authenticate)
    return write_metadata(output_path,result)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);commands=parser.add_subparsers(dest='command',required=True)
    for action in('capture','verify','publish'):
        item=commands.add_parser(action)
        for flag in('version','manifest','lock'):item.add_argument('--'+flag,required=True)
        if action!='capture':item.add_argument('--selection',required=True)
        if action!='verify':item.add_argument('--output',required=True)
        if action=='verify':item.add_argument('--published',action='store_true',help='Read back all fixed published targets without authentication or copying')
    args=parser.parse_args(argv)
    if args.command=='capture':result=capture_selection(args.version,args.manifest,args.lock,args.output)
    elif args.command=='verify':result=verify_selection(args.version,args.manifest,args.lock,args.selection,published=args.published)
    else:result=publish_selection(args.version,args.manifest,args.lock,args.selection,args.output)
    print(json.dumps(result,sort_keys=True))


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError,subprocess.SubprocessError):
        raise SystemExit('CNB image publication failed closed; inspect configured inputs and original evidence')from None

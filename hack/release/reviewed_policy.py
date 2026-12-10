"""Read bounded non-secret JSON from exact current-candidate Git blob bytes."""
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import parse_qsl, urlsplit

LIMIT=4*1024**2
SENSITIVE=re.compile(r'password|secret|token|authorization|credential|cookie|private[_-]?key|api[_-]?key|access[_-]?key|proxy',re.I)


def require(value,message):
    if not value:raise ValueError(message)


def safe_relative(value):
    require(isinstance(value,str)and re.fullmatch('[A-Za-z0-9_./-]+',value),'reviewed source requires a relative path')
    path=PurePosixPath(value)
    require(not path.is_absolute()and str(path)==value and all(p not in('','..','.','.git','.aws','.ssh','.codex','.agents','.env')
            and not p.startswith('.env.')for p in path.parts),
            'reviewed source path escapes the repository')
    return value


def git(source_root,*arguments):
    environment={k:os.environ[k]for k in('PATH','LANG','LC_ALL')if k in os.environ}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',GIT_NO_LAZY_FETCH='1',GIT_OPTIONAL_LOCKS='0',GIT_TERMINAL_PROMPT='0')
    result=subprocess.run(['git','--no-replace-objects','-c','core.hooksPath=/dev/null','-C',str(source_root),*arguments],
                          env=environment,capture_output=True,timeout=30)
    require(result.returncode==0 and len(result.stdout)<=2*LIMIT,'fixed local Git object unavailable or exceeds bound')
    return result.stdout


def read_git_blob(source_root,relative_path,source_sha,*,max_bytes=LIMIT):
    relative_path=safe_relative(relative_path)
    require(isinstance(source_sha,str)and re.fullmatch('[a-f0-9]{40}',source_sha),'full reviewed source commit required')
    require(type(max_bytes)is int and 0<max_bytes<=LIMIT,'bounded reviewed source size required')
    record=git(source_root,'ls-tree','-z',source_sha,'--',relative_path)
    require(record.endswith(b'\0')and record.count(b'\0')==1,'one tracked reviewed source blob required')
    header,name=record[:-1].split(b'\t',1);mode,kind,blob=header.decode().split()
    require(mode=='100644'and kind=='blob'and name.decode()==relative_path,'tracked regular non-executable source blob required')
    size=git(source_root,'cat-file','-s',blob).decode().strip()
    require(size.isdigit()and 0<int(size)<=max_bytes,'reviewed source blob exceeds bound')
    raw=git(source_root,'cat-file','blob',blob)
    require(len(raw)==int(size),'original reviewed Git blob bytes differ')
    return raw,blob


def nonsecret(value):
    if isinstance(value,dict):
        require(all(isinstance(key,str)and not SENSITIVE.search(key)for key in value),'credential-bearing policy fields rejected')
        for item in value.values():nonsecret(item)
    elif isinstance(value,list):
        for item in value:nonsecret(item)
    elif isinstance(value,str):
        require('PRIVATE KEY'not in value.upper(),'private material is not policy data')
        parsed=urlsplit(value)
        require(parsed.username is None and parsed.password is None
                and not any(SENSITIVE.search(key)for key,_ in parse_qsl(parsed.query,keep_blank_values=True)),
                'authenticated or credential-bearing URL rejected')
    else:require((value is None or type(value)in(bool,int,float))and(type(value)is not float or math.isfinite(value)),
                 'finite JSON-only non-secret policy required')


def load_reviewed_json(source_root,relative_path,expected_sha256,source_sha,*,max_bytes=LIMIT):
    source=Path(source_root).absolute();relative_path=safe_relative(relative_path)
    require(relative_path.endswith('.json')and not any(SENSITIVE.search(part)for part in PurePosixPath(relative_path).parts),
            'non-secret JSON policy path required')
    require(isinstance(expected_sha256,str)and re.fullmatch('[a-f0-9]{64}',expected_sha256),'original reviewed raw SHA256 required')
    require(source.is_dir()and not any(p.is_symlink()for p in(source,*source.parents)),'independent candidate checkout required')
    require(git(source,'rev-parse','HEAD').decode().strip()==source_sha,'candidate checkout differs from reviewed source')
    raw,blob=read_git_blob(source,relative_path,source_sha,max_bytes=max_bytes)
    path=source/relative_path
    require(not any(p.is_symlink()for p in(path,*path.parents))and path.is_file()and path.stat().st_nlink==1
            and path.stat().st_size==len(raw)and path.read_bytes()==raw,'working policy differs from original reviewed Git blob')
    require(hashlib.sha256(raw).hexdigest()==expected_sha256,'reviewed policy raw SHA256 differs')
    def pairs(rows):
        result={}
        for key,item in rows:
            require(key not in result,'duplicate policy JSON field rejected');result[key]=item
        return result
    def constant(_value):raise ValueError('non-finite policy number rejected')
    try:value=json.loads(raw,object_pairs_hook=pairs,parse_constant=constant)
    except (UnicodeError,json.JSONDecodeError):raise ValueError('invalid reviewed JSON policy')from None
    require(isinstance(value,dict),'reviewed JSON object required');nonsecret(value)
    return value,raw,{'commit':source_sha,'path':relative_path,'sha256':expected_sha256,'git_blob':blob}

#!/usr/bin/env python3
"""Idempotent local commits for an approved release bundle; no network or push."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

FEED='hack/release/upgrade-versions.json'
CHART_FILES={'Chart.yaml','values.yaml'}
LIMIT=4*1024*1024


def require(value,message):
    if not value:raise ValueError(message)


def read_file(path,*,empty=False):
    path=Path(path)
    require(path.is_file()and not path.is_symlink()and path.stat().st_size<=LIMIT,
            'approved input must be a bounded regular file')
    raw=path.read_bytes()
    require(len(raw)<=LIMIT and (empty or raw),'approved input is empty or exceeds bounds')
    return raw


class Checkout:
    def __init__(self,path):
        path=Path(path)
        require(path.is_dir()and not path.is_symlink(),'fresh repository checkout required')
        self.root=path.resolve()
        self.environment={key:value for key,value in os.environ.items()
            if key not in ('GIT_DIR','GIT_COMMON_DIR','GIT_WORK_TREE','GIT_INDEX_FILE',
                           'GIT_OBJECT_DIRECTORY','GIT_ALTERNATE_OBJECT_DIRECTORIES')}
        self.environment['GIT_TERMINAL_PROMPT']='0'
        require(Path(self.git('rev-parse','--show-toplevel').decode().strip()).resolve()==self.root,
                'checkout must be the repository root')
        require(not self.git('status','--porcelain','--untracked-files=all'),
                'fresh checkout must have no staged, local or untracked changes')

    def git(self,*args,index=None):
        environment=dict(self.environment)
        if index is not None:environment['GIT_INDEX_FILE']=str(index)
        result=subprocess.run(['git','-C',str(self.root),*map(str,args)],env=environment,
                              capture_output=True,timeout=180)
        require(result.returncode==0 and len(result.stdout)<=LIMIT,
                'local Git operation failed; inspect the isolated checkout before retrying')
        return result.stdout

    def head(self):return self.git('rev-parse','HEAD').decode().strip()

    def tree(self,commit='HEAD'):return self.git('rev-parse',commit+'^{tree}').decode().strip()

    def regular(self,commit,name):
        row=self.git('ls-tree',commit,'--',name).split()
        require(len(row)==4 and row[0]==b'100644'and row[1]==b'blob'and row[3].decode()==name,
                'release may update only tracked regular files')

    def commit(self,message,paths):
        self.git('add','--',*paths)
        # Respect configured signing and caller-provided Git identity. Only the
        # approved paths enter this commit; no reset, force or push is performed.
        self.git('commit','-s','-m',message,'--only','--',*paths)
        return self.head()


def chart(checkout,accepted_sha,patch):
    require(isinstance(accepted_sha,str)and re.fullmatch('[a-f0-9]{40}',accepted_sha),
            'full original accepted Chart commit required')
    approved=read_file(patch,empty=True);repo=Checkout(checkout)
    require(repo.git('cat-file','-t',accepted_sha).strip()==b'commit','accepted Chart source must be a commit')
    for name in CHART_FILES:repo.regular(accepted_sha,name)
    with tempfile.TemporaryDirectory(prefix='approved-chart-index-')as directory:
        root=Path(directory).resolve();index=root/'index';original=root/'approved.patch';original.write_bytes(approved)
        repo.git('read-tree',accepted_sha,index=index)
        if approved:repo.git('apply','--cached','--whitespace=nowarn','--',original,index=index)
        changed=repo.git('diff','--cached','--name-only','-z',accepted_sha,index=index)
        paths=[name.decode()for name in changed.split(b'\0')if name]
        require(set(paths)<=CHART_FILES,'approved Chart patch changes files outside Chart.yaml and values.yaml')
        for name in paths:
            entries=repo.git('ls-files','--stage','--',name,index=index).split()
            require(len(entries)==4 and entries[0]==b'100644'and entries[2]==b'0',
                    'Chart patch may not delete, replace or change file modes')
        expected=repo.git('write-tree',index=index).decode().strip()
        current=repo.head()
        if repo.tree()==expected:return current
        require(current==accepted_sha and approved and paths,
                'Chart main differs from the accepted source and approved result; refusing concurrent changes')
        repo.git('apply','--index','--whitespace=nowarn','--',original)
        require(repo.git('write-tree').decode().strip()==expected,'applied Chart patch differs from the approved tree')
        result=repo.commit('chore: publish approved chart',paths)
        require(repo.tree()==expected,'committed Chart tree differs from the approved tree')
        return result


def feed(checkout,target,manifest):
    approved=read_file(target);value=json.loads(read_file(manifest))
    require(isinstance(value,dict)and value.get('schema_version')==1
            and value.get('kind')=='rainbond-release-entrypoints'and value.get('ready')is True
            and value.get('test_only')is False,'approved production entrypoint manifest required')
    base=value.get('feed_base_sha256')
    require(isinstance(base,str)and re.fullmatch('[a-f0-9]{64}',base),'original approved feed hash required')
    files=value.get('files',{});expected=files.get('upgrade-versions.json',{})if isinstance(files,dict)else{}
    require(isinstance(expected,dict)and expected.get('sha256')==hashlib.sha256(approved).hexdigest()
            and type(expected.get('size'))is int and expected['size']==len(approved),
            'approved target feed differs from its entrypoint manifest')
    repo=Checkout(checkout);repo.regular('HEAD',FEED);path=repo.root/FEED
    require(path.resolve().is_relative_to(repo.root),'tracked upgrade feed escapes the checkout')
    current=read_file(path)
    if current==approved:return 'unchanged'
    require(hashlib.sha256(current).hexdigest()==base,
            'upgrade feed changed since approval; refusing to overwrite concurrent release content')
    path.write_bytes(approved)
    return repo.commit('chore: record approved upgrade feed',[FEED])


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__);commands=parser.add_subparsers(dest='command',required=True)
    item=commands.add_parser('chart');item.add_argument('--checkout',required=True)
    item.add_argument('--accepted-sha',required=True);item.add_argument('--patch',required=True)
    item=commands.add_parser('feed');item.add_argument('--checkout',required=True)
    item.add_argument('--target',required=True);item.add_argument('--manifest',required=True)
    args=parser.parse_args(argv)
    result=chart(args.checkout,args.accepted_sha,args.patch)if args.command=='chart'else feed(args.checkout,args.target,args.manifest)
    print(result)


if __name__=='__main__':
    try:main()
    except (ValueError,OSError,subprocess.SubprocessError)as error:
        raise SystemExit('approved repository update rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

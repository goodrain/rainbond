"""Fixed public scanner tools, anonymous transport, captured diagnostics."""
import json
import os
from pathlib import Path
import platform
import re
import resource
import shutil
import subprocess
import tarfile
import urllib.request
from urllib.parse import urlsplit

from platform_scan_evidence import require,canonical,sha,file_sha

HERE=Path(__file__).resolve().parent


def environment(root):
    keys={'PATH','HOME','LANG','LC_ALL','GOCACHE','GOMODCACHE','GOPROXY','SSL_CERT_FILE','SSL_CERT_DIR'}
    value={key:item for key,item in os.environ.items()if key in keys}
    for key in ('http_proxy','https_proxy','all_proxy','no_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY'):
        if key not in os.environ:continue
        item=os.environ[key]
        if key.lower()!='no_proxy':require(not urlsplit(item).username and not urlsplit(item).password,'authenticated scanner proxy rejected')
        value[key]=item
    anonymous=Path(root)/'anonymous-docker';anonymous.mkdir(exist_ok=True);(anonymous/'config.json').write_text('{"auths":{}}\n')
    value.update(DOCKER_CONFIG=str(anonymous),GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',GOTOOLCHAIN='local',GOTELEMETRY='off')
    return value


def command(args,env,timeout=1800,stdin=None,output=None,optional=False,file_limit=None):
    def bound():resource.setrlimit(resource.RLIMIT_FSIZE,(file_limit,file_limit))
    try:done=subprocess.run([str(x)for x in args],env=env,stdin=stdin,stdout=output or subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout,preexec_fn=bound if file_limit else None)
    except (OSError,subprocess.SubprocessError):raise ValueError('platform scanner tool failed; raw diagnostics suppressed')from None
    if not optional:require(done.returncode==0,'platform scanner tool failed; raw diagnostics suppressed')
    if output is None:require(len(done.stdout)<=32*1024**2,'scanner output bound')
    return done


def download(url,target,limit=128*1024**2):
    parsed=urlsplit(url);require(parsed.scheme=='https'and parsed.hostname=='github.com'and not parsed.username and not parsed.password,'fixed public scanner download required')
    request=urllib.request.Request(url,headers={'User-Agent':'rainbond-platform-security-tools'})
    try:
        with urllib.request.urlopen(request,timeout=120)as response,Path(target).open('xb')as stream:
            final=urlsplit(response.geturl());require(final.scheme=='https'and not final.username and not final.password
                and(final.hostname=='github.com'or final.hostname.endswith('.githubusercontent.com')),'scanner download redirect outside official asset storage')
            total=0
            for part in iter(lambda:response.read(1024**2),b''):
                total+=len(part);require(total<=limit,'scanner download bound');stream.write(part)
    except BaseException:
        Path(target).unlink(missing_ok=True);raise


def install(root):
    root=Path(root);root.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(platform.system()=='Linux'and platform.machine()in('x86_64','amd64'),'platform scanner uses the official AMD64 hosted toolset')
    manifest=json.loads((HERE/'platform-scan-tools.json').read_bytes());require(manifest['trivy']['version']=='0.77.0','approved Trivy0.77 required')
    env=environment(root);tools={};records={}
    for name in ('trivy','upx'):
        item=manifest[name];archive=root/(name+'.archive');download(item['url'],archive);require(file_sha(archive)==item['sha256'],'official scanner archive checksum differs')
        with tarfile.open(archive,'r:*')as tf:
            member=tf.getmember(item['member']);require(member.isreg()and 0<member.size<256*1024**2,'scanner binary member differs')
            binary=root/name
            with binary.open('xb')as out:shutil.copyfileobj(tf.extractfile(member),out)
        binary.chmod(0o500);version=command([binary,'--version'],env).stdout.decode()
        require(item['version']in version,'actual scanner tool version differs');tools[name]=str(binary)
        records[name]={'version':item['version'],'archive_sha256':item['sha256'],'binary_sha256':file_sha(binary),'origin':item['url']}
    checks=root/'trivy-checksums';download(manifest['trivy']['checksums_url'],checks,65536)
    require(file_sha(checks)==manifest['trivy']['checksums_sha256']and
        manifest['trivy']['sha256']+'  trivy_0.77.0_Linux-64bit.tar.gz'in checks.read_text(),'approved official Trivy checksum file differs')
    crane=shutil.which('crane');go=shutil.which('go');require(crane and go,'pinned crane and Go inspector required')
    info=command([go,'version','-m',crane],env).stdout.decode()
    require('\tmod\tgithub.com/google/go-containerregistry\tv0.22.1\t'in info,'crane must be the pinned reviewed module build')
    require(command([go,'version'],env).stdout.decode().startswith('go version go'+manifest['go']+' '),'approved actual Go inspector required')
    tools.update(crane=crane,go=go);records.update(crane={'module':manifest['crane']['module'],'version':'v0.22.1','binary_sha256':file_sha(crane)},go={'version':manifest['go'],'binary_sha256':file_sha(go)})
    return tools,records,env


def db_manifest(cache):
    db=Path(cache)/'db/trivy.db';meta=Path(cache)/'db/metadata.json';require(db.is_file()and meta.is_file(),'actual vulnerability DB missing')
    value=json.loads(meta.read_bytes());require(value.get('Version')==2 and value.get('UpdatedAt'),'approved DB schema and timestamp required')
    return {'schema':2,'sha256':file_sha(db),'metadata_sha256':file_sha(meta),'updated_at':value['UpdatedAt'],'bytes':db.stat().st_size}


def trivy(tools,env,cache,kind,target,output):
    args=[tools['trivy'],'--config','','--cache-dir',str(cache),kind,'--scanners','vuln','--pkg-types','os,library',
          '--skip-db-update','--skip-java-db-update','--offline-scan','--format','json','--list-all-pkgs','--ignorefile','/dev/null',
          '--ignore-unfixed=false','--vex','','--exit-code','0','--output',str(output)]
    if kind=='image':args+=['--input',str(target)]
    else:args+=[str(target)]
    return command(args,env)

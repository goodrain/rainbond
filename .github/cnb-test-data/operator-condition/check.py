"""Read exact candidate bytes and evaluate existing package conditions; never execute them."""
from pathlib import Path
import hashlib, json, os, shutil, subprocess, sys, tarfile

ROOT=Path(os.environ['RUNNER_TEMP'])/'operator-condition'
ROOT.mkdir(mode=0o700)
WORKSPACE=Path.cwd()
CONTROL=WORKSPACE/'hack/release'
sys.path.insert(0,str(CONTROL))
import platform_scan_evidence as e
import platform_go_applicability as applicability
GO=Path(shutil.which('go'));CRANE=Path(shutil.which('crane'))
assert subprocess.check_output([str(GO),'version'],text=True).startswith('go version go1.27.4 ')
assert subprocess.check_output([str(CRANE),'version'],text=True).strip()=='v0.22.1'
REPO=WORKSPACE/'operator-source'
SOURCE='e2c7ebe9927c9133a56faf5fcd0c6570f3107a23'
assert subprocess.check_output(['git','-C',str(REPO),'rev-parse','HEAD'],text=True).strip()==SOURCE
OUT=ROOT/'evidence';OUT.mkdir()
(ROOT/'anonymous').mkdir();(ROOT/'anonymous/config.json').write_text('{"auths":{}}\n')
env={k:v for k,v in os.environ.items()if k in {'PATH','HOME','LANG','LC_ALL','SSL_CERT_FILE','SSL_CERT_DIR'}}
env.update(DOCKER_CONFIG=str(ROOT/'anonymous'),GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_NOSYSTEM='1',
           GIT_TERMINAL_PROMPT='0',GOTOOLCHAIN='local',GOTELEMETRY='off',GOCACHE=str(ROOT/'go-cache'))

def call(args):
    result=subprocess.run([str(x)for x in args],env=env,capture_output=True,timeout=1800)
    if result.returncode:
        raise ValueError('read-only candidate evidence command failed: '+str(args[0]))
    return result.stdout

def write(path,value):
    e.exportable(value)
    path.write_bytes(e.canonical(value))

inputs=json.loads((WORKSPACE/'.github/cnb-test-data/operator-condition/actual-findings.json').read_bytes())
results=[]
for row in inputs:
    arch=row['architecture'];where=ROOT/arch;where.mkdir(exist_ok=True)
    image=row['image']['image'];expected=row['image']['native_digest']
    assert row['image']['source_commit']==SOURCE and row['image']['run']=='47914368628'
    assert call([CRANE,'digest',image]).decode().strip()==expected
    manifest=json.loads(call([CRANE,'manifest',image]));config=json.loads(call([CRANE,'config',image]))
    assert config['os']=='linux'and config['architecture']==arch
    assert config['config']['Cmd']==['/manager']
    assert config['config']['Labels']['org.opencontainers.image.revision']==SOURCE
    flat=where/'rootfs.tar'
    if not flat.exists():call([CRANE,'export',image,flat])
    binary=where/'manager'
    with tarfile.open(flat,'r:')as archive:
        members=[m for m in archive if m.name.lstrip('./')=='manager']
        assert len(members)==1 and members[0].isfile() and 0<members[0].size<256*1024**2
        with archive.extractfile(members[0])as source,binary.open('wb')as target:shutil.copyfileobj(source,target)
    header=binary.read_bytes()[:32]
    assert header[:6]==b'\x7fELF\x02\x01'and int.from_bytes(header[18:20],'little')=={'amd64':62,'arm64':183}[arch]
    text=call([GO,'version','-m',binary]).decode();info=e.go_info(text)
    assert info['version']=='1.27.4'and info['settings']['GOOS']=='linux'and info['settings']['GOARCH']==arch
    checksum=e.file_sha(binary)
    subject={'role':'rainbond-operator','architecture':arch,'image':image,'native_digest':expected,
             'config_digest':manifest['config']['digest'],'source_commit':SOURCE}
    physical={'magic':'ELF','elf_class':2,'elf_machine':int.from_bytes(header[18:20],'little')}
    bound={'path':'manager','original_sha256':checksum,'unpacked_sha256':checksum,'buildinfo':info}
    recipe=e.file_sha(REPO/'Dockerfile')
    # This factual candidate part is an input to the unchanged package validator.
    # It is not an original release receipt, and is never passed off as one.
    part={'kind':'rainbond-platform-native-part','role':'rainbond-operator','architecture':arch,
          'checkout':{'kind':'git','repository':'https://github.com/goodrain/rainbond-operator','commit':SOURCE},
          'original_dockerfile_sha256':recipe,'actual_dockerfile_sha256':recipe}
    receipt=applicability.collect(subject,bound,part,where/'compile-evidence',{'go':str(GO)},env)
    raw_path=WORKSPACE/'.github/cnb-test-data/operator-condition'/arch/'raw-trivy.json'
    raw=json.loads(raw_path.read_bytes())
    remaining,decisions=applicability.decisions(raw,subject,[bound],{'manager':receipt},part,raw_sha256=e.file_sha(raw_path))
    assert len(decisions)==2 and not remaining
    assert {d['advisory']for d in decisions}=={'CVE-2026-41567','CVE-2026-42306'}
    imported=[r['path']for r in receipt['packages']]
    absent=['github.com/docker/docker/daemon','github.com/docker/docker/api/server']
    assert not any(p==prefix or p.startswith(prefix+'/')for p in imported for prefix in absent)
    write(OUT/(arch+'-compile-inventory.json'),receipt)
    value={'test_only':True,'actual_original_candidate_run':47914368628,'subject':subject,'binary':{
        'path':'manager','sha256':checksum,'size':binary.stat().st_size,'physical':physical,'buildinfo':info},
        'source_tree':receipt['source_tree'],'Dockerfile_sha256':recipe,'package_count':len(imported),
        'compile_inventory_sha256':e.sha(e.canonical(receipt)),'raw_report_sha256':e.file_sha(raw_path),
        'unchanged_raw_findings':row['HIGH_CRITICAL'],'excluded_affected_packages':absent,
        'assessment_using_unchanged_validator':decisions,'remaining_candidate_problems':remaining,
        'candidate_code_executed':False,'image_rebuilt':False,'collection_host':'Linux AMD64 hosted inspector, exact Go1.27.4 GOOS/GOARCH from each actual Linux binary',
        'native_Linux_original_producer_authority':False,'formal_CVE_or_release_pass':False}
    write(OUT/(arch+'-actual-condition.json'),value);results.append(value)
    print('ACTUAL-CANDIDATE-PACKAGE-CLOSURE',arch,len(imported),'both daemon-only conditions excluded',flush=True)
write(OUT/'summary.json',{'architectures':results,'normal_original_producer_pass':False,'formal_release':False})

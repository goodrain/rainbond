"""Stage public entrypoints once; fetch the original candidate bytes at promotion."""
import argparse
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import zipfile

from dev_build_proof import canonical, require, sha, read_source
import release_build_proof as producer
from offline_source_request import checkout_chart

# CNB preparation also has a release.py. Load this sibling explicitly without
# replacing a caller's cached CNB module or depending on sys.path precedence.
_release_spec=importlib.util.spec_from_file_location('_rainbond_public_release_helper',Path(__file__).with_name('release.py'))
require(_release_spec is not None and _release_spec.loader is not None,'public release helper source is missing')
release=importlib.util.module_from_spec(_release_spec)
_release_spec.loader.exec_module(release)

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
import continuation_contract as contract
import offline_inputs

SOURCES=('rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart')
MAX_FILE=4*1024**2
MAX_CONTENTS=24*1024**2
MAX_ZIP=64*1024**2
REPOSITORY='goodrain/rainbond'


def file_names(version):
    return {'install.sh','upgrade-versions.json','chart.patch','rainbond-'+release.chart_version(version)+'.tgz'}


def source_commits(proof):
    result={}
    for name in SOURCES:
        row=proof.get('source_origins',{}).get(name,{})
        require(row.get('kind')=='git'and row.get('repository')=='https://github.com/goodrain/'+name
                and contract.commit(row.get('commit')),'entrypoint original Git source differs')
        result[name]=row['commit']
    return result


def bound_producer(reference, proof, version):
    identity=proof.get('producer',{});contract.validate_identity(identity)
    require(proof.get('schema_version')==2 and proof.get('kind')=='rainbond-normal-release-platform-producer'
        and proof.get('test_only')is False and proof.get('tag')==version and reference.get('version')==version
        and identity['repository']==reference.get('repository')==REPOSITORY
        and identity['workflow_path']=='.github/workflows/release.yml'
        and str(identity['run_id'])==reference.get('run_id')and identity['attempt']==reference.get('run_attempt')
        and identity['source_sha']==reference.get('workflow_source')and contract.digest(reference.get('file_sha256'))
        and sha(canonical(proof))==reference['file_sha256'],'entrypoint candidate producer differs')
    return identity


def timestamp(value=None):
    value=value or datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00','Z')
    parsed=datetime.datetime.fromisoformat(value.replace('Z','+00:00'))
    require(parsed.tzinfo is not None and parsed.utcoffset()==datetime.timedelta(0),'entrypoint staging timestamp must be UTC')
    return value


def manifest(reference,proof,files,feed_base_sha256,published_at):
    version=proof['tag'];identity=bound_producer(reference,proof,version)
    require(set(files)==file_names(version)and contract.digest(feed_base_sha256),'complete original entrypoint bundle required')
    require(all(isinstance(raw,bytes)and len(raw)<=MAX_FILE and(raw or name=='chart.patch')for name,raw in files.items()),
            'entrypoint file exceeds bounds or is empty')
    return {'schema_version':1,'kind':'rainbond-release-entrypoints','ready':True,'test_only':False,
        'producer':identity,'producer_file_sha256':reference['file_sha256'],'version':version,
        'source_commits':source_commits(proof),'feed_base_sha256':feed_base_sha256,'published_at':timestamp(published_at),
        'files':{name:{'sha256':sha(raw),'size':len(raw)}for name,raw in sorted(files.items())}}


def command(argv):
    result=subprocess.run(argv,capture_output=True,timeout=180)
    require(result.returncode==0 and len(result.stdout)<=MAX_FILE,'fixed entrypoint preparation command failed')
    return result.stdout


def stage(encoded,version,output,*,published_at=None,environment=None,runner=None):
    environment=os.environ if environment is None else environment;runner=runner or command
    reference=producer.decode(encoded);published_at=timestamp(published_at)
    output=Path(output);require(not output.is_symlink(),'unsafe entrypoint output directory')
    output.mkdir(parents=True,exist_ok=True);require(not any(output.iterdir()),'staging requires an empty entrypoint directory')
    with tempfile.TemporaryDirectory(prefix='release-entrypoints-stage-')as directory:
        work=Path(directory);original=work/'producer'
        reader=offline_inputs.Resolver(work/'resolved',environment)
        proof=producer.fetch_reference(encoded,version,original,producer_only=True,preparation_only=True,resolver=reader)
        identity=bound_producer(reference,proof,version)
        current={'repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
                 'attempt':int(environment['GITHUB_RUN_ATTEMPT']),
                 'source_sha':environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA'],
                 'workflow_path':'.github/workflows/release.yml'}
        require(identity==current,'entrypoints must stage in the exact candidate producer run and attempt')
        sources=source_commits(proof);binding=producer.load(original/'offline-source-bindings.json');chart=work/'chart'
        checkout_chart(proof,binding,chart)
        require(release.main(['chart-bump',version,'--chart-dir',str(chart)])==0,'fixed chart version preparation failed')
        actual=re.findall(r'^version:\s*[\'\"]?([^\s\'\"]+)',(chart/'Chart.yaml').read_text(),re.M)
        installed=re.findall(r'^\s*installVersion:\s*[\'\"]?([^\s\'\"]+)',(chart/'values.yaml').read_text(),re.M)
        require(actual==[release.chart_version(version)]and installed==[version],'fixed chart version or installVersion differs')
        runner(['helm','lint',str(chart)])
        runner(['helm','package',str(chart),'--destination',str(work)])
        package='rainbond-'+release.chart_version(version)+'.tgz'
        patch=runner(['git','-C',str(chart),'diff','--binary','--','Chart.yaml','values.yaml'])
        script=read_source('goodrain/rainbond-console','script/install-rainbond.sh',sources['rainbond-console'])
        feed=read_source(REPOSITORY,'hack/release/upgrade-versions.json',sources['rainbond'])
        require(len(script)<=MAX_FILE and len(feed)<=MAX_FILE,'fixed entrypoint source exceeds bounds')
        feed_path=work/'feed-base.json';feed_path.write_bytes(feed);feed_output=work/'upgrade-versions.json'
        require(release.main(['upgrade-versions',version,'--file',str(feed_path),'--output',str(feed_output),
            '--published-at',published_at,'--producer',str(original/'release-provenance.json')])==0,
            'fixed producer digest feed preparation failed')
        entries=json.loads(feed_output.read_bytes());target=[entry for entry in entries if entry.get('version')==version]
        require(len(target)==1 and target[0].get('images')==release.producer_upgrade_images(version,proof),
                'staged upgrade feed differs from the fixed producer digests')
        files={'install.sh':release.stamp_install_script(script.decode(),version).encode(),
               'upgrade-versions.json':feed_output.read_bytes(),'chart.patch':patch,package:(work/package).read_bytes()}
        value=manifest(reference,proof,files,sha(feed),published_at)
        for name,raw in files.items():(output/name).write_bytes(raw)
        (output/'entrypoints.json').write_bytes(canonical(value))
        return value


def unpack(raw):
    require(isinstance(raw,bytes)and 0<len(raw)<=MAX_ZIP,'entrypoint artifact ZIP exceeds bounds')
    files={};names=set()
    with zipfile.ZipFile(io.BytesIO(raw))as archive:
        entries=archive.infolist()
        require(0<len(entries)<=16 and sum(item.file_size for item in entries)<=MAX_CONTENTS,'entrypoint ZIP contents exceed bounds')
        for item in entries:
            contract.relative(item.filename[:-1]if item.is_dir()else item.filename)
            require(item.filename not in names and not stat.S_ISLNK(item.external_attr>>16),'unsafe or duplicate entrypoint ZIP member')
            names.add(item.filename)
            if item.is_dir():continue
            require('/'not in item.filename and 0<=item.file_size<=MAX_FILE,'invalid entrypoint ZIP file or size')
            files[item.filename]=archive.read(item)
            require(len(files[item.filename])==item.file_size,'entrypoint ZIP member size differs')
    return files


def original_archive(identity,reader):
    contract.validate_identity(identity)
    require(identity['repository']==REPOSITORY and identity['workflow_path']=='.github/workflows/release.yml','original entrypoint producer scope differs')
    base='/repos/'+REPOSITORY+'/actions/runs/'+str(identity['run_id'])
    run=reader.api(base+'/attempts/'+str(identity['attempt']))
    require(run.get('id')==identity['run_id']and run.get('run_attempt')==identity['attempt']
        and run.get('head_sha')==identity['source_sha']and run.get('path')==identity['workflow_path']
        and run.get('head_branch')=='main'and run.get('event')=='workflow_dispatch'
        and run.get('repository',{}).get('full_name')==REPOSITORY
        and run.get('status')=='completed'and run.get('conclusion')=='success','entrypoint original parent has not succeeded')
    name='release-entrypoints-'+str(identity['run_id'])+'.'+str(identity['attempt']);matches=[]
    for page in range(1,11):
        rows=reader.api(base+'/artifacts?per_page=100&page='+str(page))['artifacts']
        require(isinstance(rows,list)and len(matches)+len(rows)<=1000,'invalid entrypoint artifact response')
        matches.extend(row for row in rows if row.get('name')==name)
        if len(rows)<100:break
    require(len(matches)==1,'one unique original entrypoint artifact required');row=matches[0]
    require(type(row.get('id'))is int and row['id']>0 and row.get('expired')is False
        and row.get('workflow_run',{}).get('id')==identity['run_id']and row['workflow_run'].get('head_sha')==identity['source_sha']
        and type(row.get('size_in_bytes'))is int and 0<row['size_in_bytes']<=MAX_ZIP
        and re.fullmatch(r'sha256:[a-f0-9]{64}',row.get('digest','')),'original entrypoint artifact identity differs')
    location=reader.api('/repos/'+REPOSITORY+'/actions/artifacts/'+str(row['id'])+'/zip')['redirect']
    raw=reader.public(offline_inputs.storage_redirect(location),row['size_in_bytes'])
    require(len(raw)==row['size_in_bytes']and 'sha256:'+sha(raw)==row['digest'],'original entrypoint ZIP digest differs')
    return raw


def verify_upgrade_targets(raw,proof):
    """The tested/public feed must update exactly the approved four roles."""
    try:
        entries=json.loads(raw)
        release.validate_upgrade_versions(entries)
        selected=[row for row in entries if row.get('version')==proof['tag']]
        require(len(selected)==1 and selected[0].get('images')==release.producer_upgrade_images(proof['tag'],proof),
                'original public upgrade feed differs from the exact four producer targets')
    except release.ReleaseError:
        raise ValueError('original public upgrade feed differs from the approved producer') from None


def fetch_from_verified(reference,proof,reader,output):
    """Reuse an already fetched original proof; still recheck its completed parent."""
    identity=bound_producer(reference,proof,proof['tag'])
    files=unpack(original_archive(identity,reader));raw=files.pop('entrypoints.json',None)
    require(isinstance(raw,bytes)and raw,'original entrypoint manifest missing')
    value=json.loads(raw)
    require(isinstance(value,dict)and value.get('ready')is True and value.get('test_only')is False,
            'entrypoint manifest must be a real candidate object')
    expected=manifest(reference,proof,files,value.get('feed_base_sha256'),value.get('published_at'))
    require(value==expected,'original entrypoint manifest/source/file hashes differ')
    verify_upgrade_targets(files['upgrade-versions.json'],proof)
    output=Path(output);require(not output.is_symlink(),'unsafe entrypoint fetch directory');output.mkdir(parents=True,exist_ok=True)
    materialized={**files,'entrypoints.json':raw}
    for name,body in materialized.items():
        target=output/name
        require(not target.is_symlink()and(not target.exists()or target.is_file()and target.read_bytes()==body),
                'entrypoint output already contains different bytes')
    for name,body in materialized.items():(output/name).write_bytes(body)
    return value


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('command',choices=['stage','fetch'])
    parser.add_argument('--producer-ref-ap',required=True);parser.add_argument('--version',required=True)
    parser.add_argument('--output',type=Path,required=True);parser.add_argument('--published-at')
    parser.add_argument('--proof',type=Path);parser.add_argument('--reference',type=Path)
    args=parser.parse_args()
    require(bool(args.proof)==bool(args.reference),'proof and reference must be supplied together')
    if args.command=='stage':
        require(args.proof is None,'stage must fetch the original current producer')
        stage(args.producer_ref_ap,args.version,args.output,published_at=args.published_at)
    else:
        reference=producer.decode(args.producer_ref_ap)
        with tempfile.TemporaryDirectory(prefix='release-entrypoints-fetch-')as directory:
            reader=offline_inputs.Resolver(Path(directory)/'resolved',os.environ)
            if args.proof:
                proof=producer.load(args.proof)
                require(producer.load(args.reference)==reference and sha(args.proof.read_bytes())==reference['file_sha256'],
                        'original local entrypoint proof/reference bytes differ')
            else:proof=producer.fetch_reference(args.producer_ref_ap,args.version,Path(directory)/'producer',producer_only=True,resolver=reader)
            require(proof.get('tag')==args.version,'entrypoint fetch version differs')
            fetch_from_verified(reference,proof,reader,args.output)


if __name__=='__main__':
    try:main()
    except (KeyError,OSError,ValueError,release.ReleaseError,subprocess.SubprocessError,zipfile.BadZipFile)as error:
        raise SystemExit('fixed entrypoint bundle rejected: '+(str(error)if type(error)in(ValueError,release.ReleaseError)else type(error).__name__))from None

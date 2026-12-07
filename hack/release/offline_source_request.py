"""Create per-release chart/selection refs from original bound source captures."""
import argparse
import copy
import json
import os
from pathlib import Path,PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile

from dev_build_proof import canonical,digest,require,sha
from release_build_proof import load,write


def validate_binding(producer,binding):
    require(binding.get('schema_version')==1 and binding.get('kind')=='rainbond-release-offline-bindings'
        and producer['mode']==binding['mode']and producer['intent']==binding['intent']
        and producer['online_manifest']['sha256']==binding['online_manifest_sha256']
        and producer['lock']['sha256']==binding['lock_sha256']and producer['online_gates']==binding['online_gate_ref']
        and producer['platform']['producer']==binding['producer']and producer['platform']['native_jobs']==binding['native_jobs'],
        'automatic source binding belongs to another release/online/lock/gate')
    fixed=binding['fixed_sources']
    require(fixed.get('kind')=='rainbond-offline-fixed-sources'and fixed.get('schema_version')==1,'original fixed source capture missing')
    digest(fixed['rules_sha256']);return fixed


def materials(producer,binding,chart,root,resolver=None,repository=None,catalog=None):
    fixed=validate_binding(producer,binding);chart=Path(chart)
    require(chart.is_file()and not chart.is_symlink()and 0<chart.stat().st_size<=4*1024**2,'original packaged chart required')
    count=0;total=0;names=set();chart_version=None
    with tarfile.open(chart,'r:gz')as archive:
        for member in archive:
            path=PurePosixPath(member.name)
            require(path.parts and path.parts[0]=='rainbond'and not path.is_absolute()and'..'not in path.parts
                and(member.isfile()or member.isdir())and member.name not in names,'unsafe packaged chart')
            names.add(member.name);count+=1;total+=member.size
            require(count<=4096 and total<=32*1024**2,'packaged chart exceeds metadata bound')
            if member.isfile()and member.name=='rainbond/Chart.yaml':
                values=re.findall(rb'^version:\s*["\']?([^\s"\']+)',archive.extractfile(member).read(),re.M)
                require(len(values)==1,'actual chart version is missing or ambiguous');chart_version=values[0].decode()
    require('rainbond/Chart.yaml'in names,'actual Helm chart metadata required')
    require(chart_version==producer['intent']['release'].removeprefix('v').removesuffix('-release'),
        'packaged chart belongs to another release')
    root=Path(root);root.mkdir(parents=True,exist_ok=True);shutil.copyfile(chart,root/'chart.tgz')
    selection={'schema_version':1,'kind':'rainbond-offline-selection-config',
        'rainbond_version':producer['intent']['release'],**fixed['selection']}
    write(root/'selection.json',selection)
    result={'schema_version':1,'kind':'rainbond-offline-source-materials','mode':producer['mode'],
        'base_inputs':{name:copy.deepcopy(producer[name])for name in('intent','online_manifest','lock','online_gates','platform')},
        'fixed_sources':fixed,'chart_origin':binding['chart_origin'],
        'files':{name:{'sha256':sha((root/name).read_bytes()),'size':(root/name).stat().st_size}for name in('chart.tgz','selection.json')}}
    result['base_inputs']['cnb_parts']={}
    result['sdk_candidates']={};result['sdk_candidate_audit']=[]
    if resolver is not None:
        from offline_sdk_candidates import discover
        repository=repository or os.environ['GITHUB_REPOSITORY']
        catalog=catalog or Path(__file__).resolve().parents[2]/fixed['reuse_catalog_directory']
        candidates,audit=discover(resolver.read(producer['online_manifest']),root,repository,resolver,catalog)
        result['sdk_candidates']=candidates;result['sdk_candidate_audit']=audit
    write(root/'source-materials.json',result);return result


def bind(root,artifact_id,artifact_name,environment,api):
    root=Path(root);value=load(root/'source-materials.json');id=int(artifact_id);require(id>0,'actual source Artifact ID required')
    item=api('GET','repos/'+environment['GITHUB_REPOSITORY']+'/actions/artifacts/'+str(id))
    require(item.get('id')==id and item.get('name')==artifact_name and item.get('expired')is False
        and item.get('workflow_run',{}).get('id')==int(environment['GITHUB_RUN_ID'])
        and item['workflow_run'].get('head_sha')==(environment.get('GITHUB_WORKFLOW_SHA')or environment['GITHUB_SHA']),
        'actual dynamic source Artifact identity differs')
    def ref(name,expected=None):
        expected=expected or value['files'][name]
        raw=(root/name).read_bytes();require(sha(raw)==expected['sha256']and len(raw)==expected['size'],
            'actual dynamic source bytes changed')
        return {'kind':'github_artifact','repository':environment['GITHUB_REPOSITORY'],'run_id':int(environment['GITHUB_RUN_ID']),
            'attempt':int(environment['GITHUB_RUN_ATTEMPT']),'artifact_id':id,'name':artifact_name,'file':name,
            'sha256':sha(raw),'size':len(raw)}
    fixed=value['fixed_sources']
    source={'schema_version':1,'kind':'rainbond-offline-source-preparation','mode':value['mode'],'base_inputs':value['base_inputs'],
        'roi_source':fixed['roi_source'],'compressor_source':fixed['compressor_source'],'tosutil_source':fixed['tosutil_source'],
        'limits':fixed['limits'],'chart':ref('chart.tgz'),'cluster_config':ref('selection.json'),
        'image_reuse_evidence':fixed['image_reuse_evidence']}
    for key,entry in value.get('sdk_candidates',{}).items():
        row={name:entry[name]for name in('kind','producer','successful_jobs','association')}
        for name in('source_manifest','part','producer_records','resource_proof'):
            if name in entry:row[name]=ref(entry[name]['file'],entry[name])
        source['base_inputs']['cnb_parts'][key]=row
    write(root/'source.json',source);return source


def checkout_chart(proof,binding,root,runner=subprocess.run):
    origin=binding['chart_origin'];require(origin==proof['source_origins']['rainbond-chart']and
        origin['kind']=='git'and origin['repository']=='https://github.com/goodrain/rainbond-chart','original chart source differs')
    digest(origin['commit'],40);root=Path(root);require(not root.exists(),'chart destination already exists')
    root.mkdir(parents=True)
    for argv in(['git','init','--quiet',str(root)],['git','-C',str(root),'remote','add','origin',origin['repository']],
                 ['git','-C',str(root),'fetch','--quiet','--depth=1','origin',origin['commit']],
                 ['git','-C',str(root),'checkout','--quiet','--detach','FETCH_HEAD']):
        done=runner(argv,capture_output=True,timeout=180);require(done.returncode==0,'fixed original chart checkout failed')
    done=runner(['git','-C',str(root),'rev-parse','HEAD'],capture_output=True,timeout=30)
    require(done.returncode==0 and done.stdout.decode().strip()==origin['commit'],'actual chart checkout source differs')


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('command',choices=('chart','materials','bind'))
    for name in('producer','proof','bindings','chart','root','artifact-id','artifact-name'):p.add_argument('--'+name)
    a=p.parse_args()
    if a.command=='chart':checkout_chart(load(a.proof),load(a.bindings),a.root)
    elif a.command=='materials':
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
        import offline_inputs
        reader=offline_inputs.Resolver(Path(a.root)/'candidate-api',os.environ)
        materials(load(a.producer),load(a.bindings),a.chart,a.root,resolver=reader)
    else:
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'cnb-release'))
        import release_entry
        bind(a.root,a.artifact_id,a.artifact_name,os.environ,release_entry.API(os.environ.get('GH_TOKEN')))


if __name__=='__main__':
    try:main()
    except(ValueError,OSError,KeyError,subprocess.SubprocessError)as error:
        raise SystemExit('automatic source inputs rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

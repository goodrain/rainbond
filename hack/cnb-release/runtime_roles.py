"""Admit parent changes by measured content and fixed source/API fingerprints."""
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import resource
import subprocess
import tarfile
import urllib.request
import urllib.parse
import tomllib

import runtime_generation as generation

PIN=re.compile(r'docker.io/paketobuildpacks/[a-z0-9-]+:[A-Za-z0-9_.-]+@sha256:[a-f0-9]{64}\Z')
SHA=re.compile('[a-f0-9]{64}\\Z')
COMMIT=re.compile('[a-f0-9]{40}\\Z')
JAVA_PARENT_REVIEW_PATH=Path(__file__).resolve().parent/'reviewed-java-22.12-parent.json.gz'
JAVA_PARENT_REVIEW_SHA256='61edbe8711f658fe07009d42291e80a1884ddb1fbc97fc8adbc792b08b5eca67'


def load_java_parent_review():
 p=JAVA_PARENT_REVIEW_PATH;generation.require(p.is_file() and not p.is_symlink() and p.stat().st_size<=1024**2,'reviewed public parent data missing')
 raw=p.read_bytes();generation.require(hashlib.sha256(raw).hexdigest()==JAVA_PARENT_REVIEW_SHA256,'reviewed public parent data changed')
 data=json.loads(gzip.decompress(raw));generation.require(data.get('schema_version')==1 and data.get('kind')=='reviewed-paketo-java-parent-source-update','reviewed parent data schema changed')
 return data


def parent_admission_marker(data,architecture):
 return {'kind':'reviewed-public-java-parent','profile_sha256':JAVA_PARENT_REVIEW_SHA256,'image':data['current_image'],'architecture':architecture,'catalog_sha256':data['architectures'][architecture]['current_catalog_sha256'],'native_verified':False}


def reviewed_java_parent(name,image,architecture,baseline,actual):
 if name!='java':return None
 data=load_java_parent_review()
 if image!=data['current_image']:return None
 generation.require(architecture in data['architectures'] and actual.get('architecture')==architecture and actual.get('image')==image and baseline.get('image')==data['baseline_image'],'reviewed parent source or architecture differs')
 generation.require(data.get('native_rebuild_and_strict_scan_required') is True and data.get('actual_native_pass_claimed') is False,'parent data cannot replace native verification')
 row=data['architectures'][architecture]
 generation.require(baseline.get('child')==row['baseline_child'] and actual.get('child')==row['current_child'],'reviewed parent native child differs')
 generation.require(hashlib.sha256(generation.canonical(baseline['catalog'])).hexdigest()==row['baseline_catalog_sha256'] and hashlib.sha256(generation.canonical(actual['catalog'])).hexdigest()==row['current_catalog_sha256'],'reviewed parent files differ')
 return parent_admission_marker(data,architecture)


def verify_parent_admission(record,architecture):
 data=load_java_parent_review();generation.require(architecture in data['architectures'] and record.get('architecture')==architecture and record.get('image')==data['current_image'],'parent admission source differs')
 expected=parent_admission_marker(data,architecture)
 generation.require(record.get('child')==data['architectures'][architecture]['current_child'],'parent admission native child differs')
 catalog=record.get('catalog_sha256') or hashlib.sha256(generation.canonical(record['catalog'])).hexdigest()
 generation.require(catalog==expected['catalog_sha256'] and generation.canonical(record.get('parent_admission'))==generation.canonical(expected),'parent admission receipt differs')
 return data


def bind_reviewed_target(actual,target):
 if actual.get('parent_admission') is None:return
 data=verify_parent_admission(actual,actual['architecture']);updates=data['architectures'][actual['architecture']]['targets'].get(target['buildpack_id'])
 target['image']=actual['image'];target['child']=actual['child']
 if updates is None:return
 fields={'buildpack_version','source_commit','source_go_mod_sha256','sha256','original_linked_modules_sha256','expected_non_ar_modules_sha256','original_build_settings'}
 generation.require(set(updates)==fields and updates['buildpack_version']==target['buildpack_version'] and updates['original_build_settings']['GOARCH']==actual['architecture'],'reviewed target API or architecture differs')
 target.update(copy.deepcopy(updates))
 metadata=target['image_path'].lstrip('/').rsplit('/bin/',1)[0]+'/buildpack.toml'
 target['buildpack_toml_sha256']=actual['catalog'][metadata]['sha256']


def run(args,environment=None):
 value=subprocess.run([str(x) for x in args],env=environment,capture_output=True,timeout=600)
 generation.require(value.returncode==0,'runtime role inspector failed: '+str(args[0]));return value.stdout

def catalog(path):
 result={};small={};total=0
 with tarfile.open(path,'r:*') as tf:
  for member in tf:
   name=member.name.lstrip('/').rstrip('/')
   if name in ('','.'):generation.require(member.isdir(),'invalid parent root');continue
   part=PurePosixPath(name);generation.require(str(part)==name and '..'not in part.parts and '\\'not in name and name not in result,'unsafe or duplicate parent path')
   generation.require(len(result)<100000 and member.size>=0,'parent entry bound');total+=member.size;generation.require(total<=2*1024**3,'parent expanded bound')
   row={'mode':member.mode&0o777}
   if member.isfile():
    h=hashlib.sha256();stream=tf.extractfile(member);size=0;body=bytearray() if name.endswith('/buildpack.toml') else None
    while True:
     chunk=stream.read(1024**2)
     if not chunk:break
     h.update(chunk);size+=len(chunk)
     if body is not None:generation.require(size<=2*1024**2,'buildpack metadata bound');body.extend(chunk)
    generation.require(size==member.size,'parent file truncated');row.update(type='file',sha256=h.hexdigest(),bytes=size)
    if body is not None:small[name]=bytes(body);row['document']=tomllib.loads(bytes(body).decode())
   elif member.isdir():row['type']='directory'
   elif member.issym() or member.islnk():row.update(type='symlink' if member.issym() else 'hardlink',target=member.linkname)
   else:raise ValueError('unknown parent file type; source review required')
   result[name]=row
 return result,small

def source_archive(commit,work,kind="node"):
 generation.require(COMMIT.fullmatch(commit),'embedded Node source commit missing')
 work=Path(work);work.mkdir(parents=True,exist_ok=True);destination=work/('source-'+commit)
 if not destination.exists():
  repository='paketo-buildpacks/node-engine' if kind=='node' else 'goodrain/pnpm-install';uri='https://codeload.github.com/'+repository+'/tar.gz/'+commit;archive=work/(commit+'.tar.gz');total=0
  request=urllib.request.Request(uri,headers={'User-Agent':'rainbond-controlled-runtime-source'})
  with urllib.request.urlopen(request,timeout=90) as response,archive.open('xb') as out:
   generation.require(response.geturl()==uri,'fixed Node source provider redirected')
   while True:
    chunk=response.read(1024**2)
    if not chunk:break
    total+=len(chunk);generation.require(total<=(32 if kind=='node' else 64)*1024**2,'Node source archive bound');out.write(chunk)
  destination.mkdir()
  with tarfile.open(archive,'r:gz') as tf:
   members=[];total=0;seen=set()
   for m in tf:
    name=m.name.rstrip('/');part=PurePosixPath(name);generation.require(name not in seen and not part.is_absolute() and '..'not in part.parts and '\\'not in name,'unsafe source archive path');seen.add(name);total+=m.size;generation.require(0<=m.size<=32*1024**2 and total<=512*1024**2 and len(seen)<=30000,'source archive expanded bound');members.append(m)
   generation.require(members,'source archive is empty');roots={PurePosixPath(m.name).parts[0] for m in members};generation.require(len(roots)==1,'Node source archive root changed');tf.extractall(destination,filter='data')
  (destination/'archive-sha256').write_text(generation.digest(archive))
 roots=[p for p in destination.iterdir() if p.is_dir()];generation.require(len(roots)==1,'Node source root ambiguous');return roots[0],(destination/'archive-sha256').read_text()

def node_source_commit(version,work):
    import runtime_vendor
    known=runtime_vendor.load_contract()['node'].get(version)
    if known is not None:return known['source_commit']
    generation.require(generation.VERSION.fullmatch(version),'embedded Node version must be stable')
    base='https://api.github.com/repos/paketo-buildpacks/node-engine/git/'
    def read(path):
        request=urllib.request.Request(base+path,headers={'User-Agent':'rainbond-controlled-runtime-source','Accept':'application/json'})
        with urllib.request.urlopen(request,timeout=60) as response:raw=response.read(1024**2+1)
        generation.require(len(raw)<=1024**2,'Node tag metadata bound');return json.loads(raw)
    item=read('ref/tags/v'+version)['object']
    for _ in range(4):
        if item.get('type')=='commit':generation.require(COMMIT.fullmatch(item.get('sha','')),'Node tag commit malformed');return item['sha']
        generation.require(item.get('type')=='tag' and COMMIT.fullmatch(item.get('sha','')),'Node source tag is not a commit');item=read('tags/'+item['sha'])['object']
    raise ValueError('Node source tag chain exceeds bound')

def read_parent(image,architecture,work,source_commit=None):
 import tomllib
 import noble_repair
 work=Path(work);work.mkdir(parents=True,exist_ok=True);auth=work/'anonymous';auth.mkdir(exist_ok=True);(auth/'config.json').write_text('{"auths":{}}\n')
 env={k:v for k,v in os.environ.items() if k in ('PATH','LANG','LC_ALL','GOCACHE','GOMODCACHE','GOTOOLCHAIN','GOPROXY')};env.update(DOCKER_CONFIG=str(auth),GIT_CONFIG_GLOBAL='/dev/null',GIT_CONFIG_NOSYSTEM='1')
 for key in ('http_proxy','https_proxy','all_proxy','no_proxy','HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','NO_PROXY'):
  if key not in os.environ:continue
  value=os.environ[key]
  if key.lower()!='no_proxy':
   parsed=urllib.parse.urlsplit(value);generation.require(not parsed.username and not parsed.password,'authenticated proxy is outside public runtime inspection')
  env[key]=value
 child=run(['crane','digest','--platform','linux/'+architecture,image],env).decode().strip();generation.require(re.fullmatch('sha256:[a-f0-9]{64}',child),'native parent digest malformed');child_image=image.rsplit('@',1)[0]+'@'+child
 config=json.loads(run(['crane','config','--platform','linux/'+architecture,image],env));manifest=json.loads(run(['crane','manifest','--platform','linux/'+architecture,image],env));generation.require(config.get('os')=='linux' and config.get('architecture')==architecture,'parent native architecture differs')
 exported=work/'rootfs.tar'
 def limit():resource.setrlimit(resource.RLIMIT_FSIZE,(2*1024**3,2*1024**3))
 command=subprocess.run(['crane','export','--platform','linux/'+architecture,image,str(exported)],env=env,capture_output=True,timeout=600,preexec_fn=limit);generation.require(command.returncode==0 and exported.stat().st_size<=2*1024**3,'bounded parent export failed')
 files,metadata=catalog(exported);matches=[n for n in metadata if re.fullmatch(r'cnb/buildpacks/paketo-buildpacks_node-engine/[^/]+/buildpack.toml',n)];generation.require(len(matches)==1,'parent must contain one exact Node buildpack root')
 meta_name=matches[0];prefix=meta_name.rsplit('/',1)[0];document=tomllib.loads(metadata[meta_name].decode());version=prefix.rsplit('/',1)[1];generation.require(document.get('buildpack',{}).get('id')=='paketo-buildpacks/node-engine' and document['buildpack'].get('version')==version,'embedded Node metadata identity changed');generation.node_rows(document)
 binary_name=prefix+'/bin/run';generation.require(files.get(binary_name,{}).get('type')=='file','embedded Node executable must be regular');binary=work/'original-node-run'
 with tarfile.open(exported) as tf:
  matches=[m for m in tf if m.name.lstrip('/').rstrip('/')==binary_name];generation.require(len(matches)==1,'embedded Node executable ambiguous')
  with binary.open('wb') as out:
   import shutil;shutil.copyfileobj(tf.extractfile(matches[0]),out)
 info=run(['go','version','-m',binary],env).decode();settings={};deps=[];main=[]
 for line in info.splitlines()[1:]:
  fields=line.strip().split('\t')
  if len(fields)>=2 and fields[0]=='path':main.append(fields[1])
  if len(fields)>=3 and fields[0]=='dep' and fields[1]!='github.com/blakesmith/ar':deps.append({'path':fields[1],'version':fields[2],'sum':fields[3] if len(fields)>3 else ''})
  if len(fields)==2 and fields[0]=='build' and '='in fields[1]:key,value=fields[1].split('=',1);settings[key]=value
 known_targets=[t for t in noble_repair.load_recipe()['targets'] if t['buildpack_id']=='paketo-buildpacks/node-engine' and t['architecture']==architecture]
 generation.require(len(main)==1 and main[0] in {t['main_package'] for t in known_targets},'embedded Node executable main package changed')
 known_binary=files[binary_name]['sha256'] in {t['sha256'] for t in known_targets}
 commit=source_commit or node_source_commit(version,work);generation.require(COMMIT.fullmatch(commit),'locked Node source commit malformed')
 if settings.get('vcs.revision'):generation.require(settings['vcs.revision']==commit,'embedded Node VCS origin differs from source tag')
 generation.require(known_binary or bool(settings.get('vcs.revision')),'unknown unattributed Node binary requires source review')
 source,archive_sha=source_archive(commit,work);proof=generation.attest_source(source,'node')
 # Embedded SDK data may be release-generated; the code/API skeleton must still match.
 generation.require(generation.metadata_shape(document,'node')==generation.metadata_shape(tomllib.loads((source/'buildpack.toml').read_text()),'node'),'embedded Node API differs from attested source')
 packs=json.loads(config['config']['Labels'][noble_repair.LAYERS_LABEL]);diffs=config['rootfs']['diff_ids'];generation.require(len(diffs)==len(manifest['layers']),'parent layer descriptors incomplete');layers={}
 for bp,versions in packs.items():
  layers[bp]={}
  for v,row in versions.items():
   diff=row['layerDiffID'];generation.require(diffs.count(diff)==1,'Pack layer locator missing or ambiguous');layers[bp][v]={**row,'descriptor':manifest['layers'][diffs.index(diff)]}
 return {'image':image,'architecture':architecture,'child':child_image,'config_sha256':hashlib.sha256(generation.canonical(config)).hexdigest(),'catalog':files,'prefix':prefix,'version':version,'metadata_sha256':hashlib.sha256(metadata[meta_name]).hexdigest(),'metadata_text':metadata[meta_name].decode(),'source_commit':commit,'source_archive_sha256':archive_sha,'source_proof':proof,'node_sha256':files[binary_name]['sha256'],'original_build_settings':{k:v for k,v in settings.items() if k not in ('vcs.modified','DefaultGODEBUG')},'non_ar_modules_sha256':hashlib.sha256(noble_repair.canonical(sorted(deps,key=lambda row:row['path']))).hexdigest(),'layers':layers,'behavior_sha256':hashlib.sha256(generation.canonical({k:v for k,v in config.get('config',{}).items() if k!='Labels'})).hexdigest()}

def summary(value):
 result={k:copy.deepcopy(value[k]) for k in ('image','architecture','child','config_sha256','prefix','version','metadata_sha256','source_commit','source_archive_sha256','source_proof','node_sha256','original_build_settings','non_ar_modules_sha256')}|{'catalog_sha256':hashlib.sha256(generation.canonical(value['catalog'])).hexdigest(),'behavior_sha256':value.get('behavior_sha256'),'sdk_inputs':[{k:r[k] for k in ('version','arch','uri','checksum')} for r in generation.node_rows(tomllib.loads(value['metadata_text'])) if r['arch']==value['architecture']]}
 if value.get('parent_admission') is not None:result['parent_admission']=copy.deepcopy(value['parent_admission'])
 return result

def validate_source(value):
 proof=value['source_proof'];template=generation.templates()['sources'].get(proof.get('template'),{})
 generation.require(template.get('kind')=='node' and proof.get('kind')=='node' and proof.get('source_templates_sha256')==generation.TEMPLATE_SHA and proof.get('code_sha256')==hashlib.sha256(generation.canonical(template.get('files'))).hexdigest(),'unknown Node source/API fingerprint; source review required')
 generation.require(COMMIT.fullmatch(value.get('source_commit','')) and all(SHA.fullmatch(str(value.get(k,''))) for k in ('metadata_sha256','source_archive_sha256','node_sha256')),'Node source/content binding incomplete')
 return template

def inspect_pair(name,image,architecture,work,reader=read_parent,expected_source=None):
 import runtime_vendor,noble_repair
 original=runtime_vendor.load_contract()['node_roles'][name];repository=original.split('@',1)[0].rsplit(':',1)[0];generation.require(PIN.fullmatch(image) and image.startswith(repository+':'),'runtime parent must retain official provider/repository')
 baseline=reader(original,architecture,Path(work)/'baseline');actual=(reader(image,architecture,Path(work)/'current',source_commit=expected_source) if reader is read_parent else reader(image,architecture,Path(work)/'current')) if image!=original else baseline
 validate_source(baseline);template=validate_source(actual);generation.require(actual.get('behavior_sha256')==baseline.get('behavior_sha256'),'parent executable configuration changed; source review required')
 try:generation.compare_parent(baseline['catalog'],actual['catalog'],baseline['prefix'],actual['prefix'])
 except ValueError:
  admission=reviewed_java_parent(name,image,architecture,baseline,actual)
  if admission is None:raise
  actual['parent_admission']=admission
 reference=next(t for t in noble_repair.load_recipe()['targets'] if t['buildpack_id']=='paketo-buildpacks/node-engine' and t['architecture']==architecture and t['buildpack_version']==template['version'])
 generation.require(actual['non_ar_modules_sha256']==reference['expected_non_ar_modules_sha256'],'embedded Node module API changed; source review required')
 return actual

def capture(buildpacks,work,reader=read_parent,sources=None):
 import runtime_vendor,noble_repair
 work=Path(work);work.mkdir(parents=True,exist_ok=True);roles={}
 for name in runtime_vendor.load_contract()['node_roles']:
  if name not in buildpacks:continue
  roles[name]={}
  for architecture in ('amd64','arm64'):
   actual=inspect_pair(name,buildpacks[name]['image'],architecture,work/name/architecture,reader);roles[name][architecture]=summary(actual)
 result={'schema_version':1,'kind':'controlled-runtime-data','base_recipe_sha256':generation.digest(noble_repair.HERE/'noble-remediation.json'),'source_templates_sha256':generation.TEMPLATE_SHA,'roles':roles}
 if sources is not None:
  item=sources.get('pnpm-install',{});generation.require(item.get('repository')=='goodrain/pnpm-install' and COMMIT.fullmatch(str(item.get('commit',''))),'PNPM source origin changed')
  root,checksum=source_archive(item['commit'],work/'pnpm-source',kind='pnpm');proof=generation.attest_source(root,'pnpm');result['pnpm_source']={**proof,'source_commit':item['commit'],'source_archive_sha256':checksum,'source_url':'https://github.com/goodrain/pnpm-install'}
 identities={}
 for records in result['roles'].values():
  for arch,row in records.items():
   key=(arch,row['version']);identity=(row['source_commit'],row['metadata_sha256'],row['node_sha256'])
   generation.require(key not in identities or identities[key]==identity,'same Node coordinate has inconsistent source/data across parents');identities[key]=identity
 return result

def validate(plan,buildpacks):
 import runtime_vendor,noble_repair
 generation.require(isinstance(plan,dict) and plan.get('schema_version')==1 and plan.get('kind')=='controlled-runtime-data' and plan.get('source_templates_sha256')==generation.TEMPLATE_SHA and plan.get('base_recipe_sha256')==generation.digest(noble_repair.HERE/'noble-remediation.json'),'runtime data plan template differs')
 needed=set(runtime_vendor.load_contract()['node_roles'])&set(buildpacks);generation.require(set(plan.get('roles',{}))==needed,'runtime parent coverage incomplete')
 for name,records in plan['roles'].items():
  generation.require(set(records)=={'amd64','arm64'},'both native runtime content records required')
  for arch,row in records.items():
   generation.require(row['image']==buildpacks[name]['image'] and row['architecture']==arch and PIN.fullmatch(row['image']) and SHA.fullmatch(row.get('catalog_sha256','')),'runtime parent input differs from immutable lock');validate_source(row)
   if row.get('parent_admission') is not None:verify_parent_admission(row,arch)
 return True

def materialize(plan,buildpacks,architecture,work,reader=read_parent):
 import noble_repair
 validate(plan,buildpacks);recipe=copy.deepcopy(noble_repair.load_recipe());work=Path(work);work.mkdir(parents=True,exist_ok=True)
 for name,records in plan['roles'].items():
  actual=inspect_pair(name,buildpacks[name]['image'],architecture,work/name,reader,expected_source=records[architecture]['source_commit']);generation.require(summary(actual)==records[architecture],'runtime parent or source changed since lock')
  role=next(r for r in recipe['roles'] if r['role']=='buildpack-'+name and r['architecture']==architecture);role['image']=actual['image'];role['child']=actual['child'];paths=[]
  for target in recipe['targets']:
   if target['role']!=role['role'] or target['architecture']!=architecture:continue
   if target['buildpack_id']=='paketo-buildpacks/node-engine':
    target['buildpack_version']=actual['version'];target['image_path']='/'+actual['prefix']+'/bin/run';target['sha256']=actual['node_sha256'];target['source_commit']=actual['source_commit'];target['original_build_settings']=actual['original_build_settings'];target['runtime_source']=actual['source_proof'];target['runtime_original_metadata_sha256']=actual['metadata_sha256'];target['runtime_metadata_text']=actual['metadata_text']
   versions=actual['layers'].get(target['buildpack_id'],{})
   if target['buildpack_version'] not in versions and len(versions)==1:
    previous=target['buildpack_version'];target['buildpack_version']=next(iter(versions));target['image_path']=target['image_path'].replace('/'+previous+'/', '/'+target['buildpack_version']+'/')
   entry=versions.get(target['buildpack_version']);generation.require(entry is not None and entry['api']==target['api'] and entry['targets']==target['targets'],'unknown embedded buildpack API/path changed')
   target['original_layer_diff_id']=entry['layerDiffID'];target['original_layer_descriptor']=entry['descriptor'];bind_reviewed_target(actual,target);paths.append(target['image_path'])
  role['target_paths']=paths
 return recipe

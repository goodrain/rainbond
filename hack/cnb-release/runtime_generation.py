"""Generate data for fixed runtime code; unknown code or paths require review."""
import copy
import functools
import gzip
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import tomllib
import urllib.parse
import urllib.request

HERE=Path(__file__).resolve().parent
ASSETS=HERE/'runtime-vendor'
TEMPLATE_SHA='85859312180e89d928f7bfa52da3d1eceff08cefbaa7e6ea860a05ce8e77ac61'
HEX=re.compile('[a-f0-9]{64}\\Z')
VERSION=re.compile(r'(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z')

def require(ok,message):
 if not ok:raise ValueError(message)

def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()+b'\n'
def digest(path):
 with Path(path).open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()
def templates():
 p=ASSETS/'source-templates.json.gz';require(p.is_file() and not p.is_symlink() and digest(p)==TEMPLATE_SHA,'fixed source templates differ')
 return _parse_templates(p.read_bytes())
@functools.lru_cache(maxsize=1)
def _parse_templates(raw):return json.loads(gzip.decompress(raw))
def source_inventory(root):
 root=Path(root);require(root.is_dir() and not root.is_symlink(),'source root must be a real directory');result={}
 for p in sorted(root.rglob('*')):
  relative=p.relative_to(root);name=relative.as_posix()
  if relative.parts[0]=='.git':continue
  if p.is_symlink():result[name]={'type':'symlink','target':os.readlink(p)}
  elif p.is_file() and name!='buildpack.toml':result[name]={'type':'file','sha256':digest(p),'executable':bool(p.stat().st_mode&0o111)}
 return result

def metadata_shape(document,kind):
 value=copy.deepcopy(document);value['buildpack']['version']='<generated>'
 metadata=value.get('metadata',{})
 if kind=='node':metadata['dependencies']=[r for r in metadata.get('dependencies',[]) if r.get('id')!='node']
 else:
  metadata['dependencies']=[r for r in metadata.get('dependencies',[]) if r.get('id')!='pnpm']
  if 'default-versions' in metadata:metadata['default-versions']['pnpm']='<generated>'
 return value

def attest_source(root,kind):
 inventory=source_inventory(root);metadata=tomllib.loads((Path(root)/'buildpack.toml').read_text())
 version=metadata.get('buildpack',{}).get('version');require(version is None or VERSION.fullmatch(str(version)),'source version must be stable when declared')
 for name,item in templates()['sources'].items():
  if item['kind']==kind and inventory==item['files']:
   before=tomllib.loads(item['metadata'])
   require(metadata_shape(metadata,kind)==metadata_shape(before,kind),'source metadata API changed; source review required')
   if kind=='node':node_rows(metadata)
   return {'template':name,'kind':kind,'code_sha256':hashlib.sha256(canonical(inventory)).hexdigest(),'metadata_sha256':digest(Path(root)/'buildpack.toml'),'source_templates_sha256':TEMPLATE_SHA,'buildpack_version':metadata['buildpack'].get('version')}
 raise ValueError('source code or paths changed; source review required')

def node_rows(document):
 rows=[r for r in document.get('metadata',{}).get('dependencies',[]) if r.get('id')=='node'];require(rows,'Node SDK metadata missing')
 keys=set(next(r for r in tomllib.loads(templates()['sources']['node-8.13.0']['metadata'])['metadata']['dependencies'] if r['id']=='node'))
 result=[];seen=set()
 for row in rows:
  require(set(row)==keys and VERSION.fullmatch(str(row.get('version',''))),'unknown Node SDK metadata schema; source review required')
  major,minor,_=map(int,row['version'].split('.'));require(major in (18,20,22,24,26),'new Node major requires source review')
  arch=row.get('arch');require(arch in ('amd64','arm64') and row.get('os')=='linux' and row.get('name')=='Node Engine' and row.get('stacks')==['*'] and row.get('strip-components')==1,'Node SDK targets/API changed')
  uri='https://nodejs.org/dist/v'+row['version']+'/node-v'+row['version']+'-linux-'+('x64' if arch=='amd64' else 'arm64')+'.tar.xz'
  checksum=row.get('checksum','');require(re.fullmatch('sha256:[a-f0-9]{64}',checksum) and row.get('uri')==uri and row.get('source')==uri and row.get('source-checksum')==checksum,'Node SDK original URI/checksum contract changed')
  require(row.get('cpe')=='cpe:2.3:a:nodejs:node.js:'+row['version']+':*:*:*:*:*:*:*' and row.get('purl')=='pkg:generic/node@v'+row['version']+'?checksum='+checksum.split(':')[1]+'&download_url='+uri,'Node SDK package identity changed')
  require(isinstance(row.get('licenses'),list) and 0<len(row['licenses'])<=100 and all(isinstance(x,str) and 0<len(x)<=128 for x in row['licenses']) and re.fullmatch(r'\d{4}-\d\d-\d\dT00:00:00Z',str(row.get('deprecation_date',''))),'Node SDK descriptive metadata malformed')
  key=(arch,row['version']);require(key not in seen,'duplicate Node SDK target');seen.add(key)
  if major>22 or major==22 and minor>=9:result.append(copy.deepcopy(row))
 require(result and any(r['version'].startswith('24.') for r in result),'reviewed Node24 default must remain supported')
 for version in {r['version'] for r in result}:require({r['arch'] for r in result if r['version']==version}=={'amd64','arm64'},'every advertised Node version requires both native SDKs')
 return result

class Redirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,request,fp,code,message,headers,url):
  parsed=urllib.parse.urlsplit(url);require(parsed.scheme=='https' and parsed.hostname in ('nodejs.org','registry.npmjs.org') and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment,'runtime input redirect changed provider')
  return super().redirect_request(request,fp,code,message,headers,url)

def fetch_public(uri,path):
 parsed=urllib.parse.urlsplit(uri);require(parsed.scheme=='https' and parsed.hostname in ('nodejs.org','registry.npmjs.org') and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment,'runtime input must use its original public provider')
 total=0
 try:
  with urllib.request.build_opener(Redirect).open(urllib.request.Request(uri,headers={'User-Agent':'rainbond-runtime-generation'}),timeout=90) as response,Path(path).open('xb') as out:
   while True:
    body=response.read(1024**2)
    if not body:break
    total+=len(body);require(total<=512*1024**2,'runtime input exceeds compressed bound');out.write(body)
 except BaseException:Path(path).unlink(missing_ok=True);raise

def locked_file(uri,checksum,cache,fetch=fetch_public):
 algorithm,separator,value=checksum.partition(':');require(separator and algorithm in ('sha256','sha512') and re.fullmatch('[a-f0-9]{'+str(64 if algorithm=='sha256' else 128)+'}',value),'runtime input checksum malformed')
 cache=Path(cache);cache.mkdir(parents=True,exist_ok=True);require(not cache.is_symlink(),'linked input cache')
 path=cache/(algorithm+'-'+value)
 if not path.exists():
  temporary=cache/(path.name+'.partial');require(not temporary.exists() and not temporary.is_symlink(),'runtime partial cache already exists')
  try:fetch(uri,temporary);require(temporary.is_file() and not temporary.is_symlink() and temporary.stat().st_size<=512*1024**2,'runtime input not a bounded regular file');temporary.rename(path)
  finally:temporary.unlink(missing_ok=True)
 require(path.is_file() and not path.is_symlink(),'runtime input cache not regular')
 with path.open('rb') as stream:require(hashlib.file_digest(stream,algorithm).hexdigest()==value,'original runtime SDK checksum differs')
 return path

def node_fingerprint(path,row):
 require(row['arch'] in ('amd64','arm64'),'native Node architecture required');prefix='node-v'+row['version']+'-linux-'+('x64' if row['arch']=='amd64' else 'arm64');wanted=prefix+'/bin/node';seen=set();found=None;total=0
 with tarfile.open(path,'r:*') as tf:
  for member in tf:
   name=member.name.rstrip('/');part=PurePosixPath(name)
   require(name and name not in seen and str(part)==name and not part.is_absolute() and '..' not in part.parts and '\\' not in name and part.parts[0]==prefix,'unknown or unsafe Node SDK path');seen.add(name)
   require(len(seen)<=30000 and member.size>=0,'Node SDK entry bound');total+=member.size;require(total<=512*1024**2,'Node SDK expanded bound')
   if member.issym() or member.islnk():
    link=PurePosixPath(member.linkname);resolved=posixpath.normpath(posixpath.join(posixpath.dirname(name) if member.issym() else '',member.linkname));require(not link.is_absolute() and '\\' not in member.linkname and resolved.startswith(prefix+'/'),'unsafe Node SDK link')
   else:require(member.isfile() or member.isdir(),'special Node SDK entry')
   if name==wanted:
    require(member.isfile() and member.mode&0o111 and 20<=member.size<=256*1024**2,'Node binary missing or not regular executable');stream=tf.extractfile(member);head=stream.read(20);require(head[:6]==b'\x7fELF\x02\x01' and int.from_bytes(head[18:20],'little')=={'amd64':62,'arm64':183}[row['arch']],'Node SDK executable is not the expected native ELF')
    h=hashlib.sha256(head);count=len(head)
    while True:
     chunk=stream.read(1024**2)
     if not chunk:break
     h.update(chunk);count+=len(chunk)
    require(count==member.size,'Node binary truncated');found={'archive_sha256':digest(path),'node_sha256':h.hexdigest(),'node_bytes':count}
 require(found is not None,'exact Node SDK executable missing');return found

def generation_record(kind,source,inputs,output):
 files={n:digest(Path(output)/n) for n in ('runtime-profile.json','payload.tgz')}
 return {'schema_version':1,'kind':kind,'source':copy.deepcopy(source),'inputs':copy.deepcopy(inputs),'template_sha256':TEMPLATE_SHA,'generator_sha256':digest(Path(__file__)),'outputs_sha256':files,'native_verified':False,'strict_final_scan_required':True}

def generate_node(rows,architecture,cache,output,source,fetch=fetch_public):
 # Reuse the reviewed payload/file closure. Only measured original SDK identities vary.
 from runtime_vendor import load_contract
 load_contract();output=Path(output);require(output.is_dir() and not output.is_symlink(),'fresh generation directory required');profile=json.loads((ASSETS/'node-port3/runtime-profile.json').read_bytes());profile['sdks']={};inputs=[]
 require(architecture in ('amd64','arm64'),'native compiler architecture required')
 for version in {r.get('version') for r in rows}:require({r.get('arch') for r in rows if r.get('version')==version}=={'amd64','arm64'},'every generated Node SDK version requires both native architectures')
 for row in sorted(rows,key=lambda r:(r['version'],r['arch'])):
  require(row.get('arch') in ('amd64','arm64'),'unknown Node SDK architecture')
  require(VERSION.fullmatch(str(row.get('version',''))) and int(row['version'].split('.')[0]) in (22,24,26),'new Node major requires source review')
  uri='https://nodejs.org/dist/v'+row['version']+'/node-v'+row['version']+'-linux-'+('x64' if row['arch']=='amd64' else 'arm64')+'.tar.xz'
  require(row.get('uri')==uri and re.fullmatch('sha256:[a-f0-9]{64}',str(row.get('checksum',''))),'original Node URI/checksum contract changed')
  require(int(row['version'].split('.')[0])!=22 or int(row['version'].split('.')[1])>=9,'Node version is below the reviewed npm engine')
  path=locked_file(row['uri'],row['checksum'],cache,fetch);fingerprint=node_fingerprint(path,row);key=row['arch']+'/'+row['version'];require(key not in profile['sdks'],'duplicate SDK profile input');profile['sdks'][key]=fingerprint
  inputs.append({'id':'node','version':row['version'],'architecture':row['arch'],'uri':row['uri'],'checksum':row['checksum'],'bytes':path.stat().st_size,'archive_sha256':digest(path)})
 require(profile['sdks'],'native SDK set is empty');(output/'runtime-profile.json').write_bytes(canonical(profile));shutil.copyfile(ASSETS/'node-port3/payload.tgz',output/'payload.tgz')
 record=generation_record('node',source,inputs,output);(output/'generation.json').write_bytes(canonical(record));return record

def compare_parent(original,current,old_prefix,new_prefix):
 def coordinates(rows):
  result={}
  for name,row in rows.items():
   match=re.fullmatch(r'cnb/buildpacks/([^/]+)/([^/]+)/buildpack.toml',name)
   if match:
    require(match[1] not in result,'duplicate buildpack coordinate');result[match[1]]=(name.rsplit('/',1)[0],match[2])
  return result
 old_coords=coordinates(original);new_coords=coordinates(current);require(set(old_coords)==set(new_coords),'unknown parent buildpack path changed; source review required')
 for rows,prefix in ((original,old_prefix),(current,new_prefix)):
  require(rows.get(prefix+'/bin/run',{}).get('type')=='file' and rows.get(prefix+'/buildpack.toml',{}).get('type')=='file','Node metadata/executable missing')
 def normalize(rows,prefix,coords):
  result={}
  def document(value):
   value=copy.deepcopy(value)
   if isinstance(value.get('buildpack'),dict):value['buildpack'].pop('version',None)
   for order in value.get('order',[]):
    for entry in order.get('group',[]):
     key=entry.get('id','').replace('/','_')
     if key in coords:
      require(entry.get('version')==coords[key][1],'parent order references unknown child version');entry['version']='<controlled>'
   return value
  for name,value in rows.items():
   path=PurePosixPath(name);require(str(path)==name and not path.is_absolute() and '..'not in path.parts and '\\'not in name,'unsafe parent path')
   if name in (prefix+'/buildpack.toml',prefix+'/bin/run'):continue
   key='<node>'+name[len(prefix):] if name==prefix or name.startswith(prefix+'/') else name
   for bp,(root,version) in coords.items():
    if name==root or name.startswith(root+'/'):
     key='cnb/buildpacks/'+bp+'/<controlled>'+name[len(root):];break
   require(key not in result,'duplicate parent path')
   if name.endswith('/buildpack.toml') and isinstance(value.get('document'),dict):value={'type':value['type'],'mode':value['mode'],'document':document(value['document'])}
   result[key]=value
  return result
 require(normalize(original,old_prefix,old_coords)==normalize(current,new_prefix,new_coords),'unknown parent code or paths changed; source review required');return True

def validate_pnpm(pnpm):
 version=pnpm.get('version');require(isinstance(version,str) and VERSION.fullmatch(version),'PNPM version must be an exact stable release')
 require(int(version.split('.')[0])==templates()['pnpm']['major'],'new PNPM major requires source/API review')
 require(pnpm.get('uri')=='https://registry.npmjs.org/pnpm/-/pnpm-'+version+'.tgz' and re.fullmatch('sha512:[a-f0-9]{128}',str(pnpm.get('checksum',''))),'original PNPM URI/SHA512 required')
 return version

def trusted_builder():
 from runtime_vendor import load_contract
 load_contract();p=ASSETS/'provenance/npm-build.py';spec=importlib.util.spec_from_file_location('reviewed_runtime_archive_builder',p);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module

def adapter_patch():
 from runtime_vendor import load_contract
 load_contract();raw=gzip.decompress((ASSETS/'provenance/pnpm-tar8-adapter.patch.gz').read_bytes())
 text=raw.decode();first=text.split('--- a/dist/node_modules/node-gyp/package.json')[0]
 require(first.startswith('--- a/dist/node_modules/node-gyp/lib/install.js\n+++ b/dist/node_modules/node-gyp/lib/install.js\n'),'fixed adapter patch path changed')
 return first.encode()

def generate_pnpm(pnpm,cache,output,source,fetch=fetch_public):
 version=validate_pnpm(pnpm);rules=templates();config=rules['pnpm'];reference=rules['sources'].get(source.get('template'),{})
 require(source.get('kind')=='pnpm' and reference.get('kind')=='pnpm' and source.get('code_sha256')==hashlib.sha256(canonical(reference['files'])).hexdigest() and source.get('source_templates_sha256')==TEMPLATE_SHA,'PNPM source proof is outside reviewed code')
 output=Path(output);require(output.is_dir() and not output.is_symlink(),'fresh PNPM output required');original=locked_file(pnpm['uri'],pnpm['checksum'],cache,fetch);builder=trusted_builder()
 with tempfile.TemporaryDirectory(prefix='pnpm-generate-',dir=output) as directory:
  work=Path(directory).resolve();tree=builder.extract(original,work/'original');core=(tree/'dist/pnpm.cjs').read_bytes();identity=json.loads((tree/'package.json').read_bytes())
  require(identity.get('name')=='pnpm' and identity.get('version')==version,'official PNPM CLI version differs from lock')
  gyp=tree/'dist/node_modules/node-gyp';metadata=json.loads((gyp/'package.json').read_bytes())
  require(digest(gyp/'lib/install.js')==config['adapter_before_sha256'] and metadata.get('version')==config['node_gyp_version'] and metadata.get('dependencies')==config['node_gyp_dependencies'],'PNPM adapter API changed; source review required')
  patch=adapter_patch();environment={'PATH':'/usr/bin:/bin','LANG':'C','GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'}
  for flags in (['--check'],[]):subprocess.run(['git','-c','core.hooksPath=/dev/null','apply',*flags,'-'],cwd=tree,input=patch,env=environment,capture_output=True,check=True,timeout=30)
  expected=json.loads((ASSETS/'pnpm-port2/runtime-profile.json').read_bytes());after=next(r['sha256'] for r in expected['files'] if r['path']=='dist/node_modules/node-gyp/lib/install.js');require(digest(gyp/'lib/install.js')==after,'adapter output differs from fixed code')
  for package,major in [('tar',7),('cross-spawn',7)]:
   original_meta=json.loads((tree/'dist/node_modules'/package/'package.json').read_bytes())
   require(original_meta.get('name')==package and VERSION.fullmatch(str(original_meta.get('version',''))) and int(original_meta['version'].split('.')[0])==major,'PNPM bundled dependency API changed; source review required')
  require(json.loads((tree/'dist/node_modules/cross-spawn/package.json').read_bytes()).get('dependencies')=={'path-key':'^3.1.0','shebang-command':'^2.0.0','which':'^2.0.1'},'PNPM cross-spawn dependency API changed; source review required')
  inputs=[{'id':'pnpm','version':version,'uri':pnpm['uri'],'checksum':pnpm['checksum'],'archive_sha256':digest(original),'bytes':original.stat().st_size}]
  for key,name in [('tar','tar'),('cross_spawn','cross-spawn')]:
   item=config[key];archive_path=locked_file(item['uri'],'sha256:'+item['sha256'],cache,fetch);unpacked=builder.extract(archive_path,work/name);pkg=json.loads((unpacked/'package.json').read_bytes());require(pkg.get('name')==name and pkg.get('version')==item['version'],'fixed dependency identity changed')
   target=tree/'dist/node_modules'/name;require(target.is_dir() and not target.is_symlink(),'PNPM dependency layout changed; source review required');shutil.rmtree(target);shutil.copytree(unpacked,target,symlinks=True)
   inputs.append({'id':name,'version':item['version'],'uri':item['uri'],'checksum':'sha256:'+item['sha256'],'archive_sha256':digest(archive_path),'bytes':archive_path.stat().st_size})
  label='rainbond-pnpm-'+version+'-tar8.1.3-port.2'
  metadata['dependencies']['tar']='8.1.3';metadata['engines']={'node':'>=22.9.0'};metadata['rainbondVendor']={'identity':label,'source':'fixed reviewed node-gyp11.5.0 tar8 stream adapter'};(gyp/'package.json').write_text(json.dumps(metadata,indent=2)+'\n')
  identity['engines']={'node':'>=22.9.0'};identity['os']=['linux'];identity['rainbondVendor']={'identity':label,'scope':'fixed reviewed adapter; original PNPM CLI bundle preserved'};(tree/'package.json').write_text(json.dumps(identity,indent=2)+'\n')
  (tree/'rainbond-vendor.json').write_bytes(canonical({'schema_version':1,'identity':label,'upstream_distribution':False,'upstream_pnpm':version,'inputs':inputs,'source_code_sha256':source['code_sha256'],'template_sha256':TEMPLATE_SHA,'adapter_patch_sha256':hashlib.sha256(patch).hexdigest(),'native_verified':False,'strict_final_scan_required':True}))
  for p in [tree,*tree.rglob('*')]:
   if p.is_dir() and not p.is_symlink():p.chmod(0o755)
  records=builder.inventory(tree);require(records and all(r['type']=='file' for r in records),'unknown PNPM inventory path/type; source review required')
  require((tree/'dist/pnpm.cjs').read_bytes()==core,'original PNPM CLI bundle changed')
  target=output/'payload.tgz'
  with target.open('wb') as stream,gzip.GzipFile(fileobj=stream,mode='wb',filename='',mtime=0,compresslevel=9) as zipped,tarfile.open(fileobj=zipped,mode='w',format=tarfile.PAX_FORMAT) as tf:
   for p in [tree,*sorted(tree.rglob('*'))]:
    name='package'+('/'+p.relative_to(tree).as_posix() if p!=tree else '');m=tarfile.TarInfo(name);m.mode=p.stat().st_mode&0o777
    if p.is_dir():m.type=tarfile.DIRTYPE;tf.addfile(m)
    else:
     m.size=p.stat().st_size
     with p.open('rb') as body:tf.addfile(m,body)
  profile={'identity':label,'version':version,'archive_sha256':digest(target),'original_checksums':{'sha256':digest(original),'sha512':pnpm['checksum'].split(':')[1]},'files':records};(output/'runtime-profile.json').write_bytes(canonical(profile))
 record=generation_record('pnpm',source,inputs,output);record['original_cli_sha256']=hashlib.sha256(core).hexdigest();record['adapter_patch_sha256']=hashlib.sha256(patch).hexdigest();(output/'generation.json').write_bytes(canonical(record));return record

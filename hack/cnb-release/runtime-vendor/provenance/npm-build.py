#!/usr/bin/env python3
"""Rebuild an unpublished Rainbond npm vendor candidate from two official SRI inputs.
No registry access, user npm config, lifecycle execution, SDK edits or publishing.
"""
import argparse,base64,gzip,hashlib,json,os,re,shutil,stat,subprocess,tarfile,tempfile
from pathlib import Path,PurePosixPath
if not __debug__:raise RuntimeError('Verification requires Python without -O or PYTHONOPTIMIZE')
HERE=Path(__file__).resolve().parent

def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()+b'\n'
def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def verify(path,metadata,expected):
 raw=path.read_bytes();assert len(raw)==expected['bytes']and hashlib.sha256(raw).hexdigest()==expected['sha256'],'input SHA/size mismatch'
 assert 'sha512-'+base64.b64encode(hashlib.sha512(raw).digest()).decode()==expected['integrity'],'input SRI mismatch'
 assert digest(metadata)==expected['registry_metadata_sha256'],'registry metadata mismatch'
 assert json.loads(metadata.read_bytes())['dist']['integrity']==expected['integrity']

def extract(source,destination):
 destination.mkdir();seen=set();links=[];total=0
 with tarfile.open(source)as archive:
  for member in archive:
   name=PurePosixPath(member.name)
   assert member.name not in seen and name.parts[0]=='package'and not name.is_absolute()and'..'not in name.parts and'\\'not in member.name
   seen.add(member.name);assert len(seen)<=30000
   target=destination.joinpath(*name.parts)
   if member.isdir():target.mkdir(parents=True,exist_ok=True)
   elif member.isfile():
    total+=member.size;assert 0<=member.size<=16*1024**2 and total<=128*1024**2
    target.parent.mkdir(parents=True,exist_ok=True)
    with target.open('xb')as output:shutil.copyfileobj(archive.extractfile(member),output)
    target.chmod(member.mode&0o777)
   else:assert member.issym()or member.islnk();links.append((member,target))
 for member,target in links:
  link=PurePosixPath(member.linkname);assert not link.is_absolute()and'\\'not in str(link)
  origin=(target.parent if member.issym()else destination).joinpath(*link.parts).resolve()
  assert destination.resolve()in origin.parents and origin.is_file()
  target.parent.mkdir(parents=True,exist_ok=True)
  if member.issym():target.symlink_to(member.linkname)
  else:shutil.copyfile(origin,target)
 return destination/'package'

def inventory(root):
 records=[]
 for path in sorted(root.rglob('*')):
  relative=path.relative_to(root).as_posix();info=path.lstat()
  if path.is_symlink():
   resolved=path.resolve();assert root in resolved.parents and resolved.is_file()
   records.append(dict(path=relative,type='symlink',target=os.readlink(path)))
  elif path.is_file():
   assert info.st_nlink==1;records.append(dict(path=relative,type='file',bytes=info.st_size,mode=stat.S_IMODE(info.st_mode),sha256=digest(path)))
  else:assert path.is_dir()
 return records

def run(args):
 recipe=json.loads(args.recipe.read_bytes());assert digest(args.patch)==recipe['patch_sha256']
 for name,archive,metadata in(('npm-11.21.3',args.npm_archive,args.npm_metadata),('tar-8.1.3',args.tar_archive,args.tar_metadata)):verify(archive,metadata,recipe['inputs'][name])
 destination=args.destination.resolve();outputs=args.output_dir.resolve();assert not destination.exists(),'fresh output tree required';outputs.mkdir(parents=True,exist_ok=True)
 node=args.node.resolve();env=dict(PATH=str(node.parent)+':/usr/bin:/bin',LANG='C',NPM_CONFIG_UPDATE_NOTIFIER='false',GIT_CONFIG_NOSYSTEM='1',GIT_CONFIG_GLOBAL='/dev/null',GIT_CONFIG_SYSTEM='/dev/null')
 version=subprocess.check_output([str(node),'--version'],env=env,text=True,timeout=10).strip();assert version=='v'+recipe['target_node'],'exact target test/build Node required'
 with tempfile.TemporaryDirectory(prefix='vendor-rebuild-',dir=destination.parent)as temporary:
  work=Path(temporary).resolve();env['TMPDIR']=str(work)
  npm=extract(args.npm_archive,work/'npm');tar=extract(args.tar_archive,work/'tar')
  for name,pins in recipe['port_files'].items():assert digest(npm/name)==pins['before_sha256'],name
  old=npm/'node_modules/tar';assert old.is_dir()and not old.is_symlink();shutil.rmtree(old);shutil.copytree(tar,old,symlinks=True)
  declared=[line[6:]for line in args.patch.read_text().splitlines()if line.startswith('+++ b/')];assert set(declared)==set(recipe['port_files'])
  for name in declared:assert not PurePosixPath(name).is_absolute()and'..'not in PurePosixPath(name).parts
  for check in(True,False):
   command=['git','apply',*(['--check']if check else[]),str(args.patch.resolve())]
   subprocess.run(command,cwd=npm,env=env,check=True,timeout=15,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
  for name,pins in recipe['port_files'].items():assert digest(npm/name)==pins['after_sha256'],name
  identity=dict(schema_version=1,identity=recipe['identity'],upstream_npm='11.21.3',tar='8.1.3',target_node=recipe['target_node'],
                engine=recipe['engine'],source_inputs=recipe['inputs'],source_patch_sha256=recipe['patch_sha256'],security_review_required=True,upstream_distribution=False)
  (npm/'rainbond-vendor.json').write_bytes(canonical(identity))
  package_identity=json.loads((npm/'package.json').read_bytes())
  assert package_identity['version']=='11.21.3' and package_identity['rainbondVendor']['identity']==recipe['identity']==identity['identity'],'package, vendor and recipe identities must agree'
  assert package_identity['rainbondVendor']['upstream']=='npm@11.21.3' and package_identity['rainbondVendor']['tar']=='tar@8.1.3','real upstream identities must remain truthful'
  user=work/'empty-user.npmrc';user.write_text('');globalrc=work/'empty-global.npmrc';globalrc.write_text('')
  command=[str(node),'--max-old-space-size=192',str(npm/'bin/npm-cli.js'),'--offline','--ignore-scripts','--no-audit','--no-fund','--registry=http://127.0.0.1:9',
           '--userconfig='+str(user),'--globalconfig='+str(globalrc),'--cache='+str(work/'cache'),'shrinkwrap']
  result=subprocess.run(command,cwd=npm,env=env,capture_output=True,timeout=30)
  assert result.returncode==0,'offline actual-tree shrinkwrap failed'
  lock=json.loads((npm/'npm-shrinkwrap.json').read_bytes());assert lock['lockfileVersion']==3
  lock['packages']['node_modules/tar'].update(resolved=recipe['inputs']['tar-8.1.3']['url'],integrity=recipe['inputs']['tar-8.1.3']['integrity'])
  (npm/'npm-shrinkwrap.json').write_text(json.dumps(lock,sort_keys=True,indent=2)+'\n')
  # The complete published tar tree must remain byte-identical, not just its version.
  tarfiles={p.relative_to(tar).as_posix():digest(p)for p in tar.rglob('*')if p.is_file()}
  installed={p.relative_to(old).as_posix():digest(p)for p in old.rglob('*')if p.is_file()}
  assert tarfiles==installed,'official tar files changed'
  packages=[];tar_packages=[];tar_consumers=[]
  for path in sorted(npm.rglob('package.json')):
   if path.is_symlink():continue
   try:pkg=json.loads(path.read_bytes())
   except(ValueError,UnicodeDecodeError):continue
   relative=path.relative_to(npm).as_posix()
   if pkg.get('name')=='tar':tar_packages.append(dict(path=relative,version=pkg.get('version'),sha256=digest(path)))
   if isinstance(pkg.get('dependencies'),dict)and'tar'in pkg['dependencies']:
    assert pkg['dependencies']['tar']=='8.1.3';tar_consumers.append(dict(path=relative,range='8.1.3'))
   if re.fullmatch(r'(?:node_modules/(?:@[^/]+/)?[^/]+/)*package.json',relative):
    packages.append(dict(path=relative,name=pkg.get('name'),version=pkg.get('version'),engines=pkg.get('engines'),dependencies=pkg.get('dependencies',{})))
  assert tar_packages==[dict(path='node_modules/tar/package.json',version='8.1.3',sha256=digest(old/'package.json'))]
  assert len(tar_consumers)==4
  packagefile=work/'packages.json';packagefile.write_bytes(canonical(packages))
  check="const fs=require('fs'),p=require(process.argv[1]),s=require(process.argv[2]+'/node_modules/semver');for(const x of p)if(x.engines&&x.engines.node&&!s.satisfies(process.version,x.engines.node))throw Error(x.path+' engine mismatch')"
  subprocess.run([str(node),'-e',check,str(packagefile),str(npm)],env=env,check=True,capture_output=True,timeout=15)
  # Normalize directory modes only; upstream regular file permissions are retained.
  for path in npm.rglob('*'):
   if path.is_dir()and not path.is_symlink():path.chmod(0o755)
  npm.chmod(0o755);shutil.move(npm,destination)
  records=inventory(destination);raw_inventory=canonical(records);(outputs/'files.json').write_bytes(raw_inventory)
  closure=dict(schema_version=1,packages=packages,tar_packages=tar_packages,tar_consumers=tar_consumers,old_tar_packages_remaining=[],
               shrinkwrap_sha256=digest(destination/'npm-shrinkwrap.json'),official_tar_file_count=len(tarfiles),official_tar_files_sha256=hashlib.sha256(canonical(tarfiles)).hexdigest())
  (outputs/'closure.json').write_bytes(canonical(closure))
  archive=outputs/(recipe['identity']+'.tgz')
  with archive.open('wb')as output,gzip.GzipFile(fileobj=output,mode='wb',filename='',mtime=0,compresslevel=9)as compressed,tarfile.open(fileobj=compressed,mode='w',format=tarfile.PAX_FORMAT)as package:
   for path in[destination,*sorted(destination.rglob('*'))]:
    relative='package'+(''if path==destination else'/'+path.relative_to(destination).as_posix());entry=tarfile.TarInfo(relative);entry.uid=entry.gid=0;entry.uname=entry.gname='';entry.mtime=0
    if path.is_symlink():entry.type=tarfile.SYMTYPE;entry.linkname=os.readlink(path);entry.mode=0o777;package.addfile(entry)
    elif path.is_dir():entry.type=tarfile.DIRTYPE;entry.mode=0o755;package.addfile(entry)
    else:
     entry.mode=stat.S_IMODE(path.stat().st_mode);entry.size=path.stat().st_size
     with path.open('rb')as stream:package.addfile(entry,stream)
  result=dict(schema_version=1,identity=recipe['identity'],npm_version='11.21.3',real_tar_version='8.1.3',target_node=version,
              files=len(records),closure_sha256=hashlib.sha256(raw_inventory).hexdigest(),closure_metadata_sha256=digest(outputs/'closure.json'),
              recipe_sha256=digest(args.recipe),patch_sha256=digest(args.patch),archive=archive.name,archive_bytes=archive.stat().st_size,archive_sha256=digest(archive),
              published=False,security_approved=False,independent_E_review_required=True)
  (outputs/'build-result.json').write_bytes(canonical(result));print(json.dumps(result,indent=2))

if __name__=='__main__':
 parser=argparse.ArgumentParser(description=__doc__)
 for option in('node','destination','output-dir'):parser.add_argument('--'+option,type=Path,required=True)
 for option,default in(('recipe','recipe.json'),('patch','npm-tar8-port.patch'),('npm-archive','inputs/npm-11.21.3.tgz'),('npm-metadata','inputs/npm-11.21.3.registry.json'),('tar-archive','inputs/tar-8.1.3.tgz'),('tar-metadata','inputs/tar-8.1.3.registry.json')):parser.add_argument('--'+option,type=Path,default=HERE/default)
 run(parser.parse_args())

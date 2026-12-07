"""Static OS component metadata from a stopped image export; never runs image code."""
from pathlib import Path
import argparse,fnmatch,hashlib,json,re,shutil,subprocess,gzip,bz2,lzma,io,tarfile,zipfile

NAMES={'mount','umount','nsenter','unshare','systemd-homed','homectl','systemd-homework','systemd-home-fallback-shell','pam_systemd_home.so','infocmp'}
PATTERNS=('libmount.so*','libsqlite3.so*','libacl.so*','libsystemd*.so*','libudev.so*','libperl.so*')

def sha(path):
 h=hashlib.sha256()
 with path.open('rb')as stream:
  for block in iter(lambda:stream.read(1024*1024),b''):h.update(block)
 return h.hexdigest()

def contained(root,path):
 actual=path.resolve()
 if not actual.is_relative_to(root):raise ValueError('component link escapes the exact extracted image')
 return actual

def basic_collect(root,metadata):
 root=Path(root).resolve();entries=metadata['entries'];owners={};lists=[];versions={}
 status=root/'var/lib/dpkg/status'
 if status.is_file():
  for paragraph in status.read_text().split('\n\n'):
   fields={line.split(':',1)[0]:line.split(':',1)[1].strip()for line in paragraph.splitlines()if line and not line.startswith(' ')and ':'in line}
   if fields.get('Status')=='install ok installed'and fields.get('Package'):
    value={'package':fields['Package'],'version':fields.get('Version'),'architecture':fields.get('Architecture')};versions[value['package']]=value;versions[value['package']+':'+str(value['architecture'])]=value
 for path in sorted((root/'var/lib/dpkg/info').glob('*.list')):
  contained(root,path)
  if path.is_symlink()or not path.is_file():raise ValueError('dpkg list must be its real regular file')
  package=path.name[:-5];lines=path.read_text().splitlines();lists.append({'path':str(path.relative_to(root)),'sha256':sha(path),'bytes':path.stat().st_size,'owner':package,'entries':len(lines)})
  for line in lines:
   if line.startswith('/')and '..'not in Path(line).parts:owners.setdefault(str(Path(line.lstrip('/'))),set()).add(package)
 if not status.is_file()or not lists:raise ValueError('complete Debian package status/list scope is required')
 def source_mode(relative):
  seen=set()
  for _ in range(16):
   if relative in seen:raise ValueError('export metadata hardlink cycle')
   seen.add(relative);entry=entries.get(relative)
   if not entry:raise ValueError('actual component lacks its original export metadata')
   if entry['kind']=='hardlink':relative=entry['target'];continue
   if entry['kind']!='file':raise ValueError('component source metadata is not a regular payload')
   if type(entry.get('mode'))is not int or not 0<=entry['mode']<=0o7777:raise ValueError('invalid source export mode')
   return entry
  raise ValueError('export metadata hardlink chain too long')
 def fact(path):
  actual=contained(root,path);relative=str(path.relative_to(root));canonical=str(actual.relative_to(root));entry=source_mode(canonical)
  packages=sorted(owners.get(relative,set())|owners.get(canonical,set()));data={'path':relative,'resolved_path':canonical,'sha256':sha(actual),'bytes':actual.stat().st_size,'source_mode_octal':oct(entry['mode']),'source_setuid':bool(entry['mode']&0o4000),'source_setgid':bool(entry['mode']&0o2000),'source_uid':entry.get('uid'),'source_gid':entry.get('gid'),'owners':[{'name':name,'installed':versions.get(name)or versions.get(name.split(':',1)[0])}for name in packages]}
  with actual.open('rb')as stream:magic=stream.read(4)
  if magic==b'\x7fELF':
   executable=shutil.which('readelf')
   if not executable:raise ValueError('readelf required for OS ELF scope')
   p=subprocess.run([executable,'-h','-d','-l',str(actual)],text=True,capture_output=True,check=True,timeout=30,env={'PATH':__import__('os').environ['PATH'],'LC_ALL':'C'})
   data['ELF']=[line.strip()for line in p.stdout.splitlines()if any(word in line for word in ('Class:','Machine:','Type:','SONAME','NEEDED','RPATH','RUNPATH','Requesting program interpreter:'))]
  return data
 components=[];perl=[];matches={name:[]for name in ('systemd-homed','homectl','systemd-homework','systemd-home-fallback-shell','pam_systemd_home.so',)}
 for path in sorted(root.rglob('*')):
  if not(path.is_file()or path.is_symlink()):continue
  relative=str(path.relative_to(root))
  if path.name in NAMES or any(fnmatch.fnmatchcase(path.name,p)for p in PATTERNS):
   if contained(root,path).is_dir():continue
   if not path.exists():components.append({'path':relative,'dangling_symlink':True});continue
   value=fact(path);components.append(value)
   if path.name in matches:matches[path.name].append(relative)
  if path.name=='Tar.pm'and path.parent.name=='Archive':
   value=fact(path);body=path.read_text(errors='replace');version=re.search(r'\$VERSION\s*=\s*[\'\"]([^\'\"]+)',body);value['declared_version']=version[1]if version else None;perl.append(value)
 installed={v['package']:v for v in versions.values()}
 return {'config_digest':metadata['config_digest'],'export_archive_sha256':metadata['export_archive_sha256'],'archive_metadata_sha256':metadata['metadata_sha256'],'mode_authority':'original digest-bound merged-tar headers','components':components,'Archive_Tar_pm_all_rootfs_versions':perl,'all_rootfs_named_component_matches':matches,'dpkg_lists':lists,'dpkg_list_count':len(lists),'dpkg_status_sha256':sha(status)if status.is_file()else None,'installed_package_owners':sorted(installed.values(),key=lambda x:x['package']),'scope_is_not_a_global_component_absence_or_CVE_disposition':True,'candidate_application_imported_or_executed':False}


FEATURES={'Archive_Tar_package':re.compile(rb'package\s+Archive\s*::\s*Tar\s*[;{]'),'Archive_Tar_reader':re.compile(rb'\b_read_tar\b'),'home_authenticating_finish':re.compile(b'home_authenticating_finish'),'systemd_homework':re.compile(b'systemd-homework'),'io_systemd_Home':re.compile(rb'io\.systemd\.Home'),'systemd_homed':re.compile(b'systemd-homed'),'home1_marker_only_not_daemon':re.compile(rb'org\.freedesktop\.home1'),'libacl_literal':re.compile(rb'libacl\.so'),'Perl_PAR':re.compile(rb'PAR::Packer|PAR_TEMP|__DATA__.*PAR'),'UPX_packed':re.compile(b'UPX!'),'ACL_legacy_get_file':re.compile(rb'\bacl_get_file\b'),'ACL_legacy_set_file':re.compile(rb'\bacl_set_file\b'),'ACL_legacy_get_fd':re.compile(rb'\bacl_get_fd\b'),'ACL_legacy_set_fd':re.compile(rb'\bacl_set_fd\b')}
ARCHIVE_SUFFIX=re.compile(r'\.(?:tar(?:\.(?:gz|xz|bz2|zst))?|tgz|tbz2|txz|zip|whl|egg|par|deb|cpio|gz|xz|bz2|zst)$',re.I)


def carrier_magic(data):
 if data.startswith((b'PK\x03\x04',b'PK\x05\x06',b'PK\x07\x08')):return 'zip'
 if data.startswith(b'\x1f\x8b'):return 'gzip'
 if data.startswith(b'BZh'):return 'bzip2'
 if data.startswith(b'\xfd7zXZ\x00'):return 'xz'
 if len(data)>=262 and data[257:262]==b'ustar':return 'tar'
 if data.startswith((b"7z\xbc\xaf\x27\x1c",b'Rar!\x1a\x07',b'\x28\xb5\x2f\xfd',b'!<arch>\n',b'070701',b'070702',b'070707')):return 'unsupported-packed'
 return None


def content_facts(path):
 h=hashlib.sha256();hits=set();head=b'';tail=b''
 with path.open('rb')as stream:
  for data in iter(lambda:stream.read(1024*1024),b''):
   h.update(data)
   if not head:head=data[:512]
   window=tail+data
   for name,pattern in FEATURES.items():
    if pattern.search(window):hits.add(name)
   tail=window[-2048:]
 result={'carrier_magic':carrier_magic(head),'sha256':h.hexdigest(),'feature_ids':sorted(hits),'elf_magic':head[:4]==b'\x7fELF','declared_Perl_VERSION':None,'elf_class':head[4]if head[:4]==b'\x7fELF'and len(head)>5 else None,'elf_machine':int.from_bytes(head[18:20],'little')if head[:4]==b'\x7fELF'and len(head)>=20 else None}
 if result['feature_ids']and path.stat().st_size<=16*1024*1024:
  data=path.read_bytes();version=re.search(rb'\$VERSION\s*=\s*(?:eval\s+)?[\'\"]([^\'\"]+)',data);result['declared_Perl_VERSION']=version[1].decode(errors='replace')if version else None
 return result


def payload_members(path):
 """Inspect carrier magic and bounded nested bodies as data; never extract or run."""
 limit=16*1024*1024;budget=128*1024*1024;rows=[];errors=[];total=0
 def inspect(data,name,depth):
  nonlocal total
  if depth>4:errors.append('archive recursion depth: '+name);return
  def add(member,size,kind,reader=None):
   nonlocal total
   coordinate=name+'!'+member
   if '..'in Path(member).parts or member.startswith('/'):errors.append('unsafe archive coordinate: '+coordinate);return
   row={'path':coordinate,'bytes':size,'kind':kind};rows.append(row)
   if len(rows)>20000:raise ValueError('archive member count bound')
   if reader is None:return
   if size>limit or size>budget-total:row['body_inspection']='pending size budget';errors.append('bounded member: '+coordinate);return
   body=reader(limit+1)
   if len(body)!=size or len(body)>limit:raise ValueError('archive member length differs')
   total+=len(body)
   row.update(sha256=hashlib.sha256(body).hexdigest(),feature_ids=[k for k,r in FEATURES.items()if r.search(body)],ELF_magic=body[:4]==b'\x7fELF')
   if ARCHIVE_SUFFIX.search(member)or carrier_magic(body):
    inspect(body,coordinate,depth+1)
  if carrier_magic(data)=='zip':
   with zipfile.ZipFile(io.BytesIO(data))as archive:
    for member in archive.infolist():
     if member.is_dir():add(member.filename,0,'directory')
     else:
      with archive.open(member)as stream:add(member.filename,member.file_size,'file',stream.read)
   return
  opener=gzip.GzipFile if data.startswith(b'\x1f\x8b')else bz2.BZ2File if data.startswith(b'BZh')else lzma.LZMAFile if data.startswith(b'\xfd7zXZ\x00')else None
  if opener:
   with (gzip.GzipFile(fileobj=io.BytesIO(data),mode='rb')if opener is gzip.GzipFile else opener(io.BytesIO(data),'rb'))as stream:plain=stream.read(budget-total+1)
   if len(plain)>budget-total:raise ValueError('compressed expansion budget')
   if len(plain)>=262 and plain[257:262]==b'ustar':inspect(plain,name+'!uncompressed',depth+1)
   else:add('uncompressed',len(plain),'decompressed-file',io.BytesIO(plain).read)
   return
  if len(data)>=262 and data[257:262]==b'ustar':
   with tarfile.open(fileobj=io.BytesIO(data),mode='r:')as archive:
    for member in archive:
     if member.isdir():add(member.name,0,'directory')
     elif member.isfile():
      with archive.extractfile(member)as stream:add(member.name,member.size,'file',stream.read)
     elif member.issym()or member.islnk():
      if member.linkname.startswith('/')or '..'in Path(member.linkname).parts:errors.append('unresolved archive link: '+name+'!'+member.name)
      add(member.name,0,'link')
     else:errors.append('unsupported archive member: '+name+'!'+member.name)
   return
  # The state-file grammar, location and actual bytes distinguish a plain alternatives record from gzip.
  if '/var/lib/dpkg/alternatives/'in '/'+str(path)and depth==0:
   text=data.decode('utf-8');parts=text.splitlines()
   valid=(len(data)<=65536 and len(parts)>=5 and parts[0]in('auto','manual')and parts[1].startswith('/')
          and any(line and line.lstrip('-').isdigit()for line in parts[2:])
          and all(not line or line.startswith('/')or line.lstrip('-').isdigit()for line in parts[2:]))
   if valid:
    add('dpkg-alternatives-state',len(data),'plain-dpkg-alternatives',io.BytesIO(data).read);return
  errors.append('unrecognized carrier magic: '+name)
 try:
  with path.open('rb')as stream:data=stream.read(limit+1)
  if len(data)>limit:raise ValueError('carrier input size bound')
  inspect(data,path.name,0)
 except Exception as error:errors.append(type(error).__name__+': '+str(error)[:200])
 return {'members':rows,'member_count':len(rows),'inspected_uncompressed_bytes':total,'errors_or_unexamined':errors,'candidate_code_executed':False}


def collect(root,metadata):
 root=Path(root).resolve();base=basic_collect(root,metadata);entries=metadata['entries'];inventory=[];elfs=[];archives=[];features=[];perl_config=[];activation=[];errors=[];cache={};readelf=shutil.which('readelf');owners={}
 for info in (root/'var/lib/dpkg/info').glob('*.list'):
  for line in info.read_text(errors='replace').splitlines():owners.setdefault(line.lstrip('/'),set()).add(info.name[:-5])
 # Metadata records every original export entry; directory aliases remain explicit.
 reference=Path(__file__).with_name('console-os-reference-components.json');reference_hash=sha(reference)if reference.is_file()else None;reference_by_hash={}
 def references(value,trail=()):
  if isinstance(value,dict):
   if re.fullmatch('[a-f0-9]{64}',str(value.get('sha256','')))and isinstance(value.get('path'),str):reference_by_hash.setdefault(value['sha256'],[]).append({'reference_coordinate':list(trail),'published_path':value['path'],'size':value.get('size'),'mode':value.get('mode')})
   for name,child in value.items():references(child,(*trail,name))
  elif isinstance(value,list):
   for number,child in enumerate(value):references(child,(*trail,number))
 if reference.is_file():references(json.loads(reference.read_bytes()))
 paths=set(entries)|{str(p.relative_to(root))for p in root.rglob('*')}
 for relative in sorted(paths):
  path=root/relative;entry=entries.get(relative);row={'path':relative,'export':entry}
  if entry is None:
   row['capture_error']='path has no original export header';errors.append(row.copy())
  try:
   if path.is_symlink():
    target=contained(root,path);row.update(kind='symlink',resolved_path=str(target.relative_to(root)),resolved_present=target.exists())
   elif path.is_dir():row['kind']='directory'
   elif path.is_file():
    target=contained(root,path);canonical=str(target.relative_to(root));row.update(kind='hardlink'if entry and entry.get('kind')=='hardlink'else'file',resolved_path=canonical,bytes=target.stat().st_size,owners=sorted(owners.get(relative,set())|owners.get(canonical,set())))
    if canonical not in cache:cache[canonical]=content_facts(target)
    facts=cache[canonical];row.update(facts);row['signed_public_payload_matches']=reference_by_hash.get(facts['sha256'],[])
    if facts['feature_ids']:features.append({'path':relative,'sha256':facts['sha256'],'feature_ids':facts['feature_ids']})
    if facts['elf_magic']:
     if not readelf:raise ValueError('readelf unavailable for complete ELF scope')
     result=subprocess.run([readelf,'-W','-h','-l','-d','--dyn-syms',str(target)],text=True,capture_output=True,timeout=30,env={'PATH':__import__('os').environ['PATH'],'LC_ALL':'C'})
     if result.returncode:raise ValueError('readelf returned '+str(result.returncode))
     lines=result.stdout.splitlines();needed=re.findall(r'\(NEEDED\).*?\[([^]]+)\]',result.stdout);soname=re.findall(r'\(SONAME\).*?\[([^]]+)\]',result.stdout);acl_symbols=sorted(set(m[1]for line in lines if(m:=re.search(r'\b(acl_[A-Za-z0-9_]+|perm_copy(?:_fd)?|fchmodat_compat)(?:@+[A-Za-z0-9_.]+)?(?:\s+\([0-9]+\))?\s*$',line))))
     elf={'path':relative,'resolved_path':canonical,'sha256':facts['sha256'],'bytes':row['bytes'],'source_export':entry,'owners':row['owners'],'ELF_class':facts['elf_class'],'ELF_machine':facts['elf_machine'],'needed':needed,'soname':soname,'ACL_dynamic_symbols':acl_symbols,'readelf_metadata':[line.strip()for line in lines if any(word in line for word in ('Class:','Machine:','Type:','SONAME','NEEDED','RPATH','RUNPATH','Requesting program interpreter:'))]};elf['defined_symbols']=sorted({p[7] for line in lines if len(p:=line.split())>=8 and p[0].rstrip(':').isdigit() and p[6]!='UND' and p[4]in('GLOBAL','WEAK')});elf['undefined_symbols']=sorted({p[7] for line in lines if len(p:=line.split())>=8 and p[0].rstrip(':').isdigit() and p[6]=='UND' and p[4]in('GLOBAL','WEAK')});elf['ACL_interface_symbols']=[name for name in elf['undefined_symbols']if re.match(r'(?:acl_|perm_copy(?:_fd)?(?:@|$)|fchmodat_compat)',name)];elfs.append(elf)
    if ARCHIVE_SUFFIX.search(path.name)or facts['carrier_magic']:archives.append({'path':relative,'sha256':facts['sha256'],**payload_members(path)})
    if path.name in ('Config.pm','Config_heavy.pl')and('perl'in relative.lower()or'Perl'in relative):
     data=path.read_bytes();values={}
     for key in ['archlib','archlibexp','privlib','privlibexp','sitearch','sitearchexp','sitelib','sitelibexp','vendorarch','vendorarchexp','vendorlib','vendorlibexp','installbin','installscript']:
      hit=re.search((r"(?:['\"]?"+key+r"['\"]?\s*(?:=>|=)\s*['\"])([^'\"]+)").encode(),data)
      if hit:values[key]=hit[1].decode(errors='replace')
     perl_config.append({'path':relative,'sha256':facts['sha256'],'include_path_fields':values,'absolute_locations_not_captured':[v for v in values.values()if v.startswith('/')and not(root/v.lstrip('/')).exists()]})
    if any(fnmatch.fnmatchcase(path.name,pattern)for pattern in ('*homed*','*homework*','*homectl*','*home1*','*io.systemd.Home*','pam_systemd_home.so'))or any(key in facts['feature_ids']for key in ['systemd_homed','systemd_homework','io_systemd_Home']):
     item={'path':relative,'sha256':facts['sha256'],'feature_ids':facts['feature_ids']}
     if not facts['elf_magic']and path.stat().st_size<=1024*1024:
      data=path.read_text(errors='replace');item['activation_executable_paths']=sorted(set(re.findall(r'(?m)^(?:ExecStart|Exec|TryExec)\s*=\s*[-+!:@]*([^\s]+)',data)))
     activation.append(item)
   else:row['kind']=entry.get('kind','special-or-not-materialized')if entry else'not-materialized'
  except ValueError:
   # Never read a host file reached by an escaping image link.
   if path.is_symlink()and not path.resolve().is_relative_to(root):raise
   row['capture_error']='invalid original payload or ELF metadata';errors.append(row.copy())
  except Exception as error:row['capture_error']=type(error).__name__+': '+str(error)[:200];errors.append(row.copy())
  inventory.append(row)
 package_fields=[];status=(root/'var/lib/dpkg/status').read_text()
 for paragraph in status.split('\n\n'):
  fields={};key=None
  for line in paragraph.splitlines():
   if line.startswith((' ','\t'))and key:fields[key]+='\n'+line
   elif ':'in line:key,value=line.split(':',1);fields[key]=value.strip()
  if fields.get('Status')=='install ok installed':package_fields.append({key:fields.get(key)for key in ['Package','Source','Version','Architecture','Status','Depends','Pre-Depends','Provides','Conffiles']})
 info_files=[]
 for path in sorted((root/'var/lib/dpkg/info').glob('*')):
  if path.name.endswith(('.list','.md5sums'))and path.is_file():info_files.append({'path':str(path.relative_to(root)),'sha256':sha(path),'entries':path.read_text(errors='replace').splitlines()})
 diversions=[]
 for path in [root/'var/lib/dpkg/diversions',*(root/'var/lib/dpkg/alternatives').glob('*')]:
  if path.is_file():diversions.append({'path':str(path.relative_to(root)),'sha256':sha(path),'path_coordinates':sorted(set(re.findall(r'(?m)^(/[^\n]+)',path.read_text(errors='replace'))))})
 direct={row['resolved_path']for row in elfs if any(re.fullmatch(r'libacl\.so(?:\..*)?',n)for n in row['needed'])};by_name={}
 for row in elfs:
  for name in [Path(row['path']).name,*row['soname']]:by_name.setdefault(name,set()).add(row['resolved_path'])
 reaches=set(direct)
 for _ in range(len(elfs)+1):
  new={row['resolved_path']for row in elfs if any(by_name.get(name,set())&reaches for name in row['needed'])}
  if new<=reaches:break
  reaches.update(new)
 aliases=[]
 for relative,entry in entries.items():
  if entry.get('kind')not in ('symlink','hardlink'):continue
  target=root/entry['target']
  for elf in elfs:
   if elf['resolved_path']==entry['target']or target.is_dir()and elf['resolved_path'].startswith(entry['target'].rstrip('/')+'/'):
    aliases.append({'alias':relative+elf['resolved_path'][len(entry['target']):],'canonical':elf['resolved_path'],'via_export_entry':relative})
 feature_by_path={row['path']:set(row['feature_ids'])for row in features}
 perl_files=[row for row in inventory if re.search(r'(?:^|/)Archive/Tar(?:\.pmc?|/(?:File|Constant)\.pmc?)(?:\.|$)',row['path'])or bool(feature_by_path.get(row['path'],set())&{'Archive_Tar_package','Archive_Tar_reader'})]
 unresolved_archives=[{'path':a['path'],'errors':a['errors_or_unexamined']}for a in archives if a['errors_or_unexamined']]
 base.update(schema_version=2,signed_reference_components_sha256=reference_hash,packed_ELF_or_Perl_leads=[row for row in features if set(row['feature_ids'])&{'UPX_packed','Perl_PAR'}],complete_rootfs_inventory=inventory,all_ELF_files=elfs,all_ELF_count=len(elfs),ELF_logical_aliases=aliases,installed_package_fields=package_fields,all_dpkg_file_lists_and_md5sums=info_files,dpkg_diversions_and_alternatives=diversions,global_static_feature_hits=features,systemd_home_candidates_and_activation=activation,all_perl_Archive_Tar_or_renamed_implementations=perl_files,perl_Config_static_include_paths=perl_config,all_shipped_archives_and_packed_payloads=archives,libacl_consumer_scope={'direct_DT_NEEDED':[row for row in elfs if row['resolved_path']in direct],'potential_transitive_ELF_consumers':[row for row in elfs if row['resolved_path']in reaches-direct],'ACL_dynamic_symbol_users':[row for row in elfs if row['ACL_dynamic_symbols']],'literal_or_dlopen_leads':[row for row in features if set(row['feature_ids'])&{'libacl_literal','ACL_legacy_get_file','ACL_legacy_set_file','ACL_legacy_get_fd','ACL_legacy_set_fd'}],'loader_resolution_is_static_candidate_graph_not_execution':True},collection_errors=errors,unexamined_archive_payloads=unresolved_archives,collection_complete=not errors and not unresolved_archives,security_or_global_absence_disposition=None,application_or_collected_ELF_executed=False)
 return base

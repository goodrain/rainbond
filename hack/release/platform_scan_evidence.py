"""Static physical coverage and strict original scanner evidence; no exceptions."""
import ast
import base64
import copy
import csv
from email.parser import Parser
import hashlib
import json
from pathlib import Path,PurePosixPath
import posixpath
import re
import tarfile
import sys
from urllib.parse import urlsplit,parse_qsl,unquote

sys.path.append(str(Path(__file__).resolve().parents[1]/'cnb-release'))
from python_runtime_evidence import trivy_raw

MAX_FILE=2*1024**3
MAX_ROOT=8*1024**3
SHA256=re.compile('[a-f0-9]{64}\\Z')


def require(ok,message):
    if not ok:raise ValueError(message)


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':')).encode()
def sha(data):return hashlib.sha256(data).hexdigest()
def file_sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb')as stream:
        for part in iter(lambda:stream.read(1024**2),b''):h.update(part)
    return h.hexdigest()


def exportable(value):
    """Raw output is preserved only when it contains no source/credential data."""
    forbidden={'code','codelines','code_lines','sourcecode','source_code','snippet','content','contents','filecontent'}
    sensitive=re.compile(r'(^|[-_])(password|passwd|token|secret|api[-_]?key|access[-_]?key|credential|signature|sig|authorization)([-_]|$)',re.I)
    sensitive_names={'password','passwd','pwd','token','accesstoken','refreshtoken','idtoken','secret','clientsecret','apikey',
        'accesskey','accesskeyid','awsaccesskeyid','credential','authorization','auth','signature','sig','xamzsignature',
        'xamzcredential','xgoogsignature','xgoogcredential','code'}
    def string(item):
        # Inspect values as well as key names: DATABASE_URL is not itself a
        # credential keyword, but URI userinfo and signed/auth parameters are.
        for _ in range(5):
            candidates=re.findall(r'[A-Za-z][A-Za-z0-9+.-]*://[^\s<>"\']+',item)
            if'?'in item:candidates.append(item)
            tail=item.partition('=')[2]if'='in item else item
            if tail.startswith('//'):candidates.append(tail)
            for text in candidates:
                try:parsed=urlsplit(text)
                except ValueError:raise ValueError('unparseable URI in raw evidence')from None
                require(parsed.username is None and parsed.password is None,'URI userinfo is not exportable')
                require(all(not data or not(sensitive.search(key)or re.sub('[^a-z0-9]','',key.lower())in sensitive_names)for key,data in parse_qsl(parsed.query,keep_blank_values=True)),
                        'sensitive URI parameter is not exportable')
            decoded=unquote(item)
            if decoded==item:break
            item=decoded
        else:raise ValueError('nested encoded URI content is not exportable')
    def walk(item):
        if isinstance(item,dict):
            for key,entry in item.items():
                require(str(key).lower()not in forbidden or entry in (None,'',[],{}),'raw source-bearing diagnostics are not exportable')
                if str(key).lower()=='env' and isinstance(entry,list):
                    for line in entry:
                        name,_,data=str(line).partition('=')
                        require(not data or re.search(r'(TOKEN|PASSWORD|SECRET|PRIVATE_KEY|API_KEY|ACCESS_KEY|CREDENTIAL|AUTHORIZATION|REPORTING_DSN)',name,re.I)is None,
                                'credential-bearing image configuration is not exportable')
                walk(entry)
        elif isinstance(item,list):
            for entry in item:walk(entry)
        elif isinstance(item,str):string(item)
    walk(value);return value


def image_raw(body,config,architecture):
    value=trivy_raw(body,config,architecture);exportable(value);return value


def problems(raw):
    require(raw.get('SchemaVersion')==2 and isinstance(raw.get('Results'),list),'actual scanner results missing')
    result=[]
    if (raw.get('Metadata',{}).get('OS')or{}).get('EOSL')is True:result.append('OS_EOL_coverage')
    for target in raw['Results']:
        if target.get('ModifiedFindings')or target.get('ExperimentalModifiedFindings'):result.append('modified_or_suppressed_findings')
        for row in target.get('Vulnerabilities')or[]:
            severity=row.get('Severity')
            require(severity in ('UNKNOWN','LOW','MEDIUM','HIGH','CRITICAL'),'scanner severity missing')
            if severity in ('UNKNOWN','HIGH','CRITICAL'):result.append({'target':target.get('Target'),'package':row.get('PkgName'),
                'version':row.get('InstalledVersion'),'advisory':row.get('VulnerabilityID'),'severity':severity})
    return result


def relative(name):
    while name.startswith('./'):name=name[2:]
    name=name.lstrip('/').rstrip('/');parts=PurePosixPath(name)
    require(name and str(parts)==name and '..'not in parts.parts and '\\'not in name,'unsafe rootfs path')
    return name


class DataOnlyTar(tarfile.TarFile):
    def chown(self,*args,**kwargs):
        # Never apply archive ownership, including internal hardlink fallbacks.
        return

    def chmod(self,member,path):
        # Hardlink fallback extraction can use an original TarInfo internally.
        # Strip special bits here as well as in the explicit extraction copy.
        safe=copy.copy(member)
        if safe.mode is not None:safe.mode&=0o777
        return super().chmod(safe,path)


def archive_entry(member,name):
    require(type(member.mode)is int and member.mode>=0 and type(member.uid)is int and member.uid>=0
        and type(member.gid)is int and member.gid>=0,'unknown original archive permission or ownership')
    row={'path':name,'archive_mode':format(member.mode&0o7777,'04o'),'uid':member.uid,'gid':member.gid,
        'type':'file'if member.isfile()else'directory'if member.isdir()else'symlink'if member.issym()else'hardlink'}
    if member.issym()or member.islnk():row['link_target']=member.linkname
    return row


def materialize(archive,destination):
    """Materialize a flattened export as data, with container-root links bounded."""
    destination=Path(destination);destination.mkdir(mode=0o700);records=[];seen=set();total=0;metadata=[];root_seen=False
    with DataOnlyTar.open(archive,'r:*')as tf:
        members=[]
        for original in tf:
            if original.name.rstrip('/')in ('','.'):
                require(original.isdir()and not root_seen,'invalid or duplicate rootfs root entry');root_seen=True
                metadata.append(archive_entry(original,'.'));continue
            member=copy.copy(original);name=relative(member.name)
            require(name not in seen and len(seen)<250000,'duplicate rootfs path or file bound');seen.add(name)
            require(not any(p.startswith('.wh.')for p in PurePosixPath(name).parts),'rootfs is not a complete merged export')
            require(member.isdir()or member.isfile()or member.issym()or member.islnk(),'unhandled rootfs member; coverage incomplete')
            require(0<=member.size<=MAX_FILE,'rootfs file bound');total+=member.size;require(total<=MAX_ROOT,'rootfs expanded bound')
            member.name=name
            row={'path':name,'mode':member.mode&0o777,'type':'file'if member.isfile()else'directory'if member.isdir()else'link'}
            original_metadata=archive_entry(original,name)
            if member.isfile():
                data=tf.extractfile(original);h=hashlib.sha256();count=0
                for part in iter(lambda:data.read(1024**2),b''):count+=len(part);h.update(part)
                require(count==member.size,'truncated physical file');row.update(sha256=h.hexdigest(),bytes=count)
                original_metadata.update(sha256=h.hexdigest(),bytes=count)
            elif member.issym():
                row['target']=original.linkname
                target=posixpath.normpath(original.linkname.lstrip('/')if original.linkname.startswith('/')else posixpath.join(posixpath.dirname(name),original.linkname))
                target=relative(target);member.linkname=posixpath.relpath(target,posixpath.dirname(name)or'.')
            elif member.islnk():row['target']=original.linkname;member.linkname=relative(original.linkname)
            metadata.append(original_metadata)
            # The separate original header record is authoritative metadata.
            # The host copy remains data-only and may not gain special bits or
            # ownership from an untrusted image, even when the scanner is root.
            member.mode&=0o777;member.uid=None;member.gid=None;member.uname=None;member.gname=None
            members.append(member);records.append(row)
        tf.extractall(destination,members=members,filter='data')
    files={row['path']:row for row in records if row['type']=='file'}
    for name,row in files.items():require(file_sha(destination/name)==row['sha256'],'physical extraction changed source bytes')
    return {'tree_sha256':sha(canonical(sorted(records,key=lambda x:x['path']))),'file_count':len(records),
            'bytes':total,'files':files,'archive_metadata_entries':sorted(metadata,key=lambda x:x['path'])}


def verify_archive_metadata(value,subject,merged_tar_sha256,merged_tree_sha256,file_count):
    exportable(value);entries=value.get('entries',[])
    require(value.get('schema_version')==1 and value.get('kind')=='rainbond-original-rootfs-tar-metadata'and value.get('subject')==subject
        and value.get('merged_tar_sha256')==merged_tar_sha256 and value.get('merged_tree_sha256')==merged_tree_sha256
        and SHA256.fullmatch(merged_tar_sha256 or'')and SHA256.fullmatch(merged_tree_sha256 or'')
        and isinstance(entries,list)and 0<len(entries)<=250001 and value.get('entries_sha256')==sha(canonical(entries)),
        'original archive metadata binding differs')
    seen=set();legacy=[]
    for row in entries:
        name=row.get('path');kind=row.get('type');mode=row.get('archive_mode','')
        require(isinstance(name,str)and name not in seen and(name=='.'or relative(name)==name)
            and kind in('file','directory','symlink','hardlink')and isinstance(mode,str)and re.fullmatch('[0-7]{4}',mode)
            and type(row.get('uid'))is int and row['uid']>=0 and type(row.get('gid'))is int and row['gid']>=0,
            'invalid original archive metadata entry');seen.add(name)
        if name=='.':require(kind=='directory','invalid archive root metadata');continue
        old={'path':name,'mode':int(mode,8)&0o777,'type':'link'if kind in('symlink','hardlink')else kind}
        if kind=='file':
            require(SHA256.fullmatch(row.get('sha256',''))and type(row.get('bytes'))is int and 0<=row['bytes']<=MAX_FILE,'original archive file metadata incomplete')
            old.update(sha256=row['sha256'],bytes=row['bytes'])
        elif kind in('symlink','hardlink'):
            require(isinstance(row.get('link_target'),str),'original archive link target missing');old['target']=row['link_target']
        legacy.append(old)
    require(len(legacy)==file_count and sha(canonical(sorted(legacy,key=lambda x:x['path'])))==merged_tree_sha256,
        'original archive metadata does not match the verified physical tree')
    return True


def packages(raw,types=None):
    result=set()
    for target in raw.get('Results',[]):
        if types is not None and target.get('Type')not in types:continue
        for row in target.get('Packages')or[]:
            name=row.get('Name');version=row.get('Version')
            if name and version:result.add((name.lower().replace('_','-'),str(version).removeprefix('v')))
    return result


def literal(path,name):
    require(path.is_file()and path.stat().st_size<=2*1024**2,'actual package code identity missing')
    tree=ast.parse(path.read_bytes())
    for node in tree.body:
        if isinstance(node,ast.Assign)and any(isinstance(t,ast.Name)and t.id==name for t in node.targets):
            try:return ast.literal_eval(node.value)
            except (ValueError,TypeError):break
    raise ValueError('actual package version is not a static audited identity')


def python_version(value):
    # Date-style releases such as certifi may spell the same numeric field with
    # leading zeros in code and without them in wheel metadata. Retain originals.
    value=str(value)
    if re.fullmatch('[0-9]+(?:\.[0-9]+)*',value):return tuple(int(part)for part in value.split('.'))
    return value


def wheel_record(root,site,metadata):
    record=metadata.parent/'RECORD';require(record.is_file()and not record.is_symlink()and record.stat().st_size<=8*1024**2,
        'actual Python RECORD hash coverage missing')
    root=root.resolve();seen=set();hashed={};unhashed=[];rows=[];removed=[];missing_bytecode=[]
    with record.open(newline='')as stream:
        for row in csv.reader(stream):
            require(len(row)==3 and len(rows)<300000,'invalid Python RECORD row')
            name,expected,size=row;require(name and '\\'not in name and '\x00'not in name,'unsafe Python RECORD path')
            logical=Path(posixpath.normpath(str(root/name.lstrip('/')if name.startswith('/')else site/name)))
            target=logical.resolve()
            require(logical.is_relative_to(root)and target.is_relative_to(root)and logical not in seen,'Python RECORD escapes root or repeats a file');seen.add(logical)
            path=str(logical.relative_to(root))
            if expected:
                algorithm,separator,digest=expected.partition('=');require(separator and algorithm in('sha256','sha384','sha512','blake2b'),'Python RECORD strong hash required')
                require(re.fullmatch('[0-9]+',size)and int(size)<=MAX_FILE,'Python RECORD file size invalid')
                require(re.fullmatch('[A-Za-z0-9_-]+={0,2}',digest),'Python RECORD digest invalid')
                decoded=base64.b64decode(digest+'='*(-len(digest)%4),altchars=b'-_',validate=True)
                require(len(decoded)==hashlib.new(algorithm).digest_size and base64.urlsafe_b64encode(decoded).rstrip(b'=').decode()==digest.rstrip('='),'Python RECORD digest invalid')
            else:require(logical==record or logical.suffix=='.pyc','unhashed Python runtime/package file')
            if not target.is_file():
                # Audited Console Dockerfile cleanup, not a general RECORD
                # exemption: exact venv/site paths, exact directory component.
                # A missing generated .pyc also needs its retained hashed source.
                require(not logical.exists()and not logical.is_symlink()and logical==target,'Python RECORD missing file or dangling link')
                relative_path=logical.relative_to(root)
                console_site=Path('app/ui/py_venv/lib/python3.11/site-packages')
                tests=relative_path.is_relative_to(console_site)and 'tests'in relative_path.relative_to(console_site).parts[:-1]
                generated=relative_path.is_relative_to(Path('app/ui/py_venv'))and logical.suffix=='.pyc'and not expected and not size
                require(tests and(expected or generated)or generated,'Python RECORD missing file has no reviewed cleanup explanation')
                reason='console-tests-directory'if tests else'console-generated-bytecode'
                row={'path':path,'record_hash':expected,'record_size':size,'absent_after_reviewed_cleanup':reason}
                removed.append(row);rows.append(row)
                if not tests:missing_bytecode.append(logical)
                continue
            require(target.stat().st_size<=MAX_FILE,'Python RECORD file bound')
            actual_sha=file_sha(target)
            if expected:
                require(int(size)==target.stat().st_size,'Python RECORD file size drift')
                h=hashlib.new(algorithm)
                with target.open('rb')as data:
                    for chunk in iter(lambda:data.read(1024**2),b''):h.update(chunk)
                require(base64.urlsafe_b64encode(h.digest()).rstrip(b'=').decode()==digest.rstrip('='),'actual Python RECORD file hash drift')
                hashed[logical]=actual_sha
            else:
                unhashed.append(logical)
            rows.append({'path':path,'record_hash':expected,'actual_sha256':actual_sha,'bytes':target.stat().st_size})
    require(metadata in hashed,'Python RECORD does not hash its actual METADATA')
    require(all(bytecode_source(path)in hashed for path in missing_bytecode),'removed generated bytecode has no RECORD-verified source')
    return {'record_sha256':file_sha(record),'record_files_checked':len(rows),'record_files_sha256':sha(canonical(sorted(rows,key=lambda x:x['path']))),
            'record_files_present':len(rows)-len(removed),'record_cleanup_removed_count':len(removed),
            'record_cleanup_removed_sha256':sha(canonical(sorted(removed,key=lambda x:x['path']))),
            'metadata_record_sha256':hashed[metadata]},hashed,unhashed


def bytecode_source(path):
    if path.parent.name=='__pycache__':return path.parent.parent/(path.name.split('.cpython-',1)[0].split('.pypy',1)[0]+'.py')
    return path.with_suffix('.py')


def python_packages(root):
    root=Path(root).resolve();result=[];sites=set();covered={};bytecode=[];records={}
    code={'django':('django/__init__.py','VERSION'),'certifi':('certifi/__init__.py','__version__'),
          'requests':('requests/__version__.py','__version__'),'urllib3':('urllib3/_version.py','__version__'),
          'cryptography':('cryptography/__about__.py','__version__'),'pyopenssl':('OpenSSL/version.py','__version__')}
    metadata_paths=[p for p in sorted(root.rglob('METADATA'))+sorted(root.rglob('PKG-INFO'))if p.parent.name.endswith(('.dist-info','.egg-info'))]
    for path in metadata_paths:
        # Nested vendored RECORD files describe their original wheel, including
        # historical caches/scripts that were never installed here. Their actual
        # metadata, RECORD and payload must all belong to a verified root wheel.
        if path.parent.parent.name not in('site-packages','dist-packages'):continue
        if not(path.parent/'RECORD').is_file():continue
        site=path.parent.parent;proof,hashed,unhashed=wheel_record(root,site,path);records[path]=(proof,hashed)
        covered.update(hashed);bytecode.extend(unhashed);sites.add(site)
    for path in metadata_paths:
        require(not path.is_symlink()and path.stat().st_size<=2*1024**2,'unsafe physical package metadata')
        body=path.read_bytes();metadata=Parser().parsestr(body.decode());name=metadata.get('Name','').lower().replace('_','-');version=metadata.get('Version','')
        require(name and version,'physical Python package identity incomplete')
        row={'name':name,'version':version,'metadata_path':str(path.relative_to(root)),'metadata_sha256':sha(body)}
        if path in records:proof,hashed=records[path]
        else:
            # Vendored distribution metadata may be owned by its enclosing
            # installed wheel. It still needs that wheel's actual file hash.
            owners=[value for value in records.values()if path in value[1]]
            require(owners,'actual Python RECORD hash coverage missing');proof,hashed=owners[0]
        row.update(proof);row['metadata_record_sha256']=hashed[path]
        if name in code:
            source,field=code[name];file=path.parent.parent/source;actual=literal(file,field)
            actual='.'.join(str(x)for x in actual[:3])if name=='django'and isinstance(actual,tuple)else str(actual)
            require(python_version(actual)==python_version(version),'installed Python code and metadata version disagree')
            require(file in hashed,'Python RECORD does not cover actual version code')
            row.update(code_path=str(file.relative_to(root)),code_sha256=file_sha(file),code_record_sha256=hashed[file])
        result.append(row)
    for file in bytecode:
        require(file.name=='RECORD'or bytecode_source(file)in covered,'unhashed bytecode has no RECORD-verified source')
    inventory={}
    record_files={path.parent/'RECORD'for path in records}
    for site in sites:
        for file in site.rglob('*'):
            if not file.is_file():continue
            resolved=file.resolve();require(resolved.is_relative_to(root),'Python runtime code escapes root')
            require(file in covered or file in record_files or file.suffix=='.pyc'and bytecode_source(file)in covered,'Python runtime file lacks RECORD coverage')
            name=str(file.relative_to(root));inventory[name]={'path':name,'sha256':file_sha(file)}
    for row in result:row['site_code_inventory_sha256']=sha(canonical(sorted(inventory.values(),key=lambda x:x['path'])))
    return result


def python_coverage(actual,raw):
    found={(name,python_version(version))for name,version in packages(raw,{'python-pkg'})}
    require(all((row['name'],python_version(row['version']))in found for row in actual),'actual Python packages missing from physical scanner coverage')
    for row in actual:
        require(SHA256.fullmatch(row.get('record_sha256',''))and row.get('record_files_checked',0)>0
                and SHA256.fullmatch(row.get('record_files_sha256',''))and row.get('metadata_record_sha256')==row.get('metadata_sha256')
                and SHA256.fullmatch(row.get('site_code_inventory_sha256','')),'physical Python RECORD proof incomplete')
        if row.get('code_path'):require(row.get('code_record_sha256')==row.get('code_sha256'),'actual code RECORD binding differs')


def os_packages(root):
    root=Path(root);apk=root/'lib/apk/db/installed';dpkg=root/'var/lib/dpkg/status';result=[]
    if apk.is_file():
        for block in apk.read_text().split('\n\n'):
            fields=dict(line.split(':',1)for line in block.splitlines()if':'in line)
            if fields:
                require(fields.get('P')and fields.get('V'),'actual APK package identity incomplete')
                result.append({'name':fields['P'],'version':fields['V']})
    if dpkg.is_file():
        for block in dpkg.read_text().split('\n\n'):
            fields=Parser().parsestr(block)
            if fields.get('Status')=='install ok installed':
                require(fields.get('Package')and fields.get('Version'),'actual DPKG package identity incomplete')
                result.append({'name':fields['Package'],'version':fields['Version']})
    require(not(apk.is_file()or dpkg.is_file())or result,'physical OS package database has no inventory')
    return result


def os_coverage(actual,raw):
    found=set()
    for target in raw.get('Results',[]):
        if target.get('Class')=='os-pkgs':found.update(packages({'Results':[target]}))
    require(all((row['name'].lower().replace('_','-'),row['version'])in found for row in actual),'physical OS packages missing from scanner coverage')


def node_packages(root):
    root=Path(root);result=[]
    for path in root.rglob('package.json'):
        if'node_modules'not in path.relative_to(root).parts:continue
        require(path.stat().st_size<=2*1024**2,'physical Node metadata bound');body=path.read_bytes();value=json.loads(body)
        if value.get('name')and value.get('version'):result.append({'name':value['name'],'version':value['version'],'metadata_sha256':sha(body)})
    return result


def node_coverage(actual,raw):
    found=packages(raw,{'npm','yarn','pnpm','node-pkg'})
    require(all((row['name'].lower().replace('_','-'),row['version'])in found for row in actual),'physical Node packages missing from scanner coverage')


def physical_binary(path):
    path=Path(path)
    with path.open('rb')as stream:header=stream.read(64)
    return {'sha256':file_sha(path),'bytes':path.stat().st_size,'header_hex':header.hex(),'header_sha256':sha(header)}


def linux_elf_platform(physical,info,architecture,binary_sha256):
    """ELF64 machine/ABI plus actual Go GOOS; OSABI=SYSV alone is insufficient."""
    if not isinstance(physical,dict)or architecture not in('amd64','arm64'):return None
    if not isinstance(binary_sha256,str)or physical.get('sha256')!=binary_sha256 or not SHA256.fullmatch(binary_sha256):return None
    try:header=bytes.fromhex(physical.get('header_hex',''))
    except (TypeError,ValueError):return None
    size=physical.get('bytes');settings=info.get('settings',{})
    if len(header)!=64 or sha(header)!=physical.get('header_sha256')or type(size)is not int or not 64<=size<=MAX_FILE:return None
    if header[:7]!=b'\x7fELF\x02\x01\x01'or header[7]not in(0,3)or header[8]!=0:return None
    number=lambda start,length:int.from_bytes(header[start:start+length],'little')
    if number(16,2)not in(2,3)or number(18,2)!={'amd64':62,'arm64':183}[architecture]or number(20,4)!=1:return None
    offset=number(32,8);count=number(56,2)
    if number(52,2)!=64 or number(54,2)!=56 or not count or offset<64 or offset+56*count>size:return None
    if settings.get('GOOS')!='linux'or settings.get('GOARCH')!=architecture:return None
    return {'format':'ELF','bits':64,'goos':'linux','goarch':architecture,'osabi':'sysv'if header[7]==0 else'linux',
        'header_sha256':physical['header_sha256'],'binary_sha256':binary_sha256,'bytes':size}


def go_info(text):
    lines=text.splitlines();require(lines and re.search(r': go[0-9]+\.[0-9]+(?:\.[0-9]+)?$',lines[0]),'actual Go build-info missing')
    version=lines[0].rsplit(': go',1)[1];rows=[{'name':'stdlib','version':version}];settings={};pending=None;entrypoint=''
    for line in lines[1:]:
        fields=line.strip().split('\t')
        if fields[0]in('dep','mod')and len(fields)>=3:
            if fields[0]=='mod'and fields[2]=='(devel)':pending=None;continue
            value=fields[2].removeprefix('v');checksum=fields[3]if len(fields)>3 else''
            row={'name':fields[1],'requested_version':value,'requested_sum':checksum,'version':value,'sum':checksum};rows.append(row);pending=row
        elif fields[0]=='=>':
            require(len(fields)>=3 and pending is not None and 'replacement'not in pending,'unbound or incomplete effective Go replacement')
            replacement={'path':fields[1],'version':fields[2].removeprefix('v'),'sum':fields[3]if len(fields)>3 else''}
            pending.update(replacement=replacement,version=replacement['version'],sum=replacement['sum']);pending=None
        elif fields[0]=='path'and len(fields)==2:entrypoint=fields[1]
        elif fields[0]=='build'and len(fields)==2 and'='in fields[1]:
            key,value=fields[1].split('=',1)
            if value.startswith('"'):
                value=ast.literal_eval(value);require(isinstance(value,str),'invalid quoted actual Go setting')
            require(key not in settings,'duplicate actual Go build setting');settings[key]=value
    require(len({row['name']for row in rows})==len(rows),'duplicate actual Go module identity')
    for row in rows:
        require(not row['name'].startswith(('./','../','/'))and row['name'],'invalid original Go module identity')
        if row['name']in('github.com/docker/docker','github.com/oam-dev/kubevela','github.com/docker/cli'):
            effective=effective_go_module(row)
            require(effective['path']==row['name']and effective['version']not in('','(devel)'),'affected module uses an unreviewed fork/local replacement')
    return {'version':version,'path':entrypoint,'packages':rows,'settings':settings,'raw_buildinfo_sha256':sha(text.encode())}


def effective_go_module(row):
    return row.get('replacement')or{'path':row['name'],'version':row['version'],'sum':row.get('sum','')}


def local_go_modules(info):
    return [row for row in info['packages']if effective_go_module(row)['path'].startswith(('./','../','/'))or effective_go_module(row)['version']in('','(devel)')]


def go_coverage(info,raw,source_receipt=None):
    found=packages(raw,{'gobinary'})
    local=local_go_modules(info)
    if local:
        require(source_receipt is not None,'unversioned/local Go dependency coverage requires exact source proof')
        import platform_local_go_sources
        platform_local_go_sources.verify(info,source_receipt)
    require(all((effective_go_module(row)['path'].lower().replace('_','-'),effective_go_module(row)['version'])in found for row in info['packages']if row not in local),
            'Go standard library or effective module coverage missing')

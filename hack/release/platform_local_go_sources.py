"""Explicit source coverage for two managed local modules; no vulnerability waiver."""
import hashlib
import json
from pathlib import Path,PurePosixPath
import re
import tarfile

import platform_scan_evidence as e

MANAGED={
    'github.com/coreos/etcd':{'replacement':'./third_party/coreos-etcd','requested_version':'3.3.13+incompatible','markers':['LICENSE','NOTICE']},
    'github.com/goodrain/rainbond-oam':{'replacement':'./third_party/rainbond-oam','requested_version':'0.0.0-20260616140235-3b1f45c9b5d6',
        'markers':['SOURCE_NOTICE.md','UPSTREAM_PROVENANCE.json']},
}
SOURCE_FIELDS=('GoFiles','CgoFiles','CFiles','CXXFiles','MFiles','HFiles','FFiles','SFiles','SwigFiles','SwigCXXFiles','SysoFiles','EmbedFiles')


def path(value):
    e.require(isinstance(value,str)and value and not any(c in value for c in('\\','\x00','\n','\r'))and not value.startswith('/')
        and str(PurePosixPath(value))==value and all(p not in('.','..','.git')for p in PurePosixPath(value).parts),'unsafe source archive path')
    return value


def tree_hash(files):
    root={}
    for row in files:
        parts=path(row['path']).split('/');node=root
        for part in parts[:-1]:
            e.require(part not in node or isinstance(node[part],dict),'source file/directory collision');node=node.setdefault(part,{})
        e.require(parts[-1]not in node,'duplicate source archive file');node[parts[-1]]=(row['mode'],row['git_blob_sha1'])
    def visit(node):
        chunks=[]
        for name,value in sorted(node.items(),key=lambda item:(item[0]+('/'if isinstance(item[1],dict)else'')).encode()):
            mode,digest=('40000',visit(value))if isinstance(value,dict)else value
            chunks.append(mode.encode()+b' '+name.encode()+b'\0'+bytes.fromhex(digest))
        body=b''.join(chunks);return hashlib.sha1(b'tree '+str(len(body)).encode()+b'\0'+body).hexdigest()
    return visit(root)


def commit_tree(body,commit):
    e.require(isinstance(body,str)and len(body.encode())<=2*1024**2,'source commit object missing')
    raw=body.encode();e.require(hashlib.sha1(b'commit '+str(len(raw)).encode()+b'\0'+raw).hexdigest()==commit,'source commit object hash differs')
    match=re.match(r'tree ([a-f0-9]{40})\n',body);e.require(match,'source commit tree header missing');return match.group(1)


def read_archive(archive,commit,tree,commit_object):
    files=[];total=0
    e.require(commit_tree(commit_object,commit)==tree,'source commit/tree binding differs')
    with tarfile.open(archive,'r:')as stream:
        e.require(stream.pax_headers.get('comment')==commit,'source archive commit differs from actual producer')
        for member in stream:
            name=path(member.name.rstrip('/'))
            if member.isdir():continue
            e.require(member.isfile()and 0<=member.size<=e.MAX_FILE and len(files)<200000,'unregistered source symlink or unsupported archive entry')
            total+=member.size;e.require(total<=e.MAX_ROOT,'source archive expanded bound')
            h=hashlib.sha256();blob=hashlib.sha1(b'blob '+str(member.size).encode()+b'\0');count=0
            data=stream.extractfile(member)
            for chunk in iter(lambda:data.read(1024**2),b''):h.update(chunk);blob.update(chunk);count+=len(chunk)
            e.require(count==member.size,'source archive file truncated')
            files.append({'path':name,'mode':'100755'if member.mode&0o111 else'100644','bytes':count,'sha256':h.hexdigest(),'git_blob_sha1':blob.hexdigest()})
    files.sort(key=lambda row:row['path']);e.require(files and tree_hash(files)==tree,'source archive omits or changes actual Git tree files')
    return {'kind':'rainbond-exact-git-source-archive','schema_version':1,'source_commit':commit,'source_tree':tree,'git_commit_object':commit_object,
        'archive_sha256':e.file_sha(archive),'archive_bytes':Path(archive).stat().st_size,'files_bytes':total,'file_count':len(files),
        'files':files,'files_sha256':e.sha(e.canonical(files))}


def capture(source,commit,tree,where,command,env):
    archive=Path(where)/('source-'+commit+'.tar')
    if not archive.exists():
        with archive.open('xb')as output:command(['git','-c','core.attributesFile=/dev/null','-C',source,'archive','--format=tar',commit],env,output=output,file_limit=e.MAX_ROOT)
    commit_object=command(['git','-C',source,'cat-file','commit',commit],env).stdout.decode()
    return read_archive(archive,commit,tree,commit_object)


def identity(module):
    rule=MANAGED.get(module['name']);replacement=module.get('replacement',{})
    e.require(rule and replacement.get('path')==rule['replacement']and replacement.get('version')=='(devel)'and replacement.get('sum','')==''
        and module.get('requested_version')==rule['requested_version']and module.get('version')=='(devel)'and module.get('sum','')=='',
        'local module is not an explicitly managed source replacement')
    return rule


def provenance(value,rule,files):
    e.require(value.get('upstream_module')=='github.com/goodrain/rainbond-oam'and value.get('upstream_version')=='v'+rule['requested_version']
        and re.fullmatch('[a-f0-9]{40}',value.get('upstream_commit',''))and value['upstream_commit'].startswith(rule['requested_version'].rsplit('-',1)[-1])
        and re.fullmatch(r'h1:[A-Za-z0-9+/]{43}=',value.get('upstream_module_h1','')),'managed OAM upstream provenance differs')
    expected=dict(value.get('source_files_sha256',{}));changes=value.get('modified_files',{})
    e.require(expected and set(changes)<=set(expected),'managed OAM source census missing')
    for name,change in changes.items():
        e.require(change.get('before_sha256')==expected[name]and e.SHA256.fullmatch(change.get('after_sha256','')),'managed OAM change is not registered')
        expected[name]=change['after_sha256']
    e.require(set(files)==set(expected)|{'SOURCE_NOTICE.md','UPSTREAM_PROVENANCE.json'},'managed OAM source files missing or unregistered')
    e.require(all(path(name)and files[name]['sha256']==digest for name,digest in expected.items()),'managed OAM source file hash differs')


def census(name,root,rows,files):
    result=[]
    for row in rows:
        module=row.get('module',{})
        if module.get('path')!=name:continue
        rule=MANAGED[name]
        e.require(module.get('effective_path')==rule['replacement']and module.get('version')in('','(devel)')and not module.get('sum')
            and module.get('requested_version')==rule['requested_version'],'compiled local package module identity differs')
        directory=path(row.get('source_directory',''));selected=row.get('source_files',[])
        e.require((directory==root or directory.startswith(root+'/'))and selected and len(set(selected))==len(selected),'local package source census incomplete')
        e.require(all(path(p)and p in files and(p==directory or p.startswith(directory+'/'))for p in selected),'compiled local package source file missing or outside module')
        result.append({'path':row['path'],'directory':directory,'source_files':selected})
    e.require(result,'local module package inventory missing');return result


def collect(source,info,rows,archive):
    result={};source=Path(source).resolve();all_files={f['path']:f for f in archive['files']}
    for module in e.local_go_modules(info):
        rule=identity(module);root=rule['replacement'][2:];where=source/root
        e.require(where.is_dir()and where.resolve()==where,'local module source root escapes producer archive')
        expected={p:f for p,f in all_files.items()if p.startswith(root+'/')};actual={}
        for file in where.rglob('*'):
            e.require(not file.is_symlink(),'unregistered local source symlink')
            if file.is_dir():continue
            e.require(file.is_file()and file.resolve().is_relative_to(where),'local source file escapes producer archive')
            name=str(file.relative_to(source));e.require(name in expected and e.file_sha(file)==expected[name]['sha256']and file.stat().st_size==expected[name]['bytes'],'local source file not covered by exact archive')
            actual[name]=expected[name]
        e.require(actual==expected and actual,'local source archive or checkout omits files')
        relative={p[len(root)+1:]:row for p,row in actual.items()}
        e.require(all(name in relative for name in['go.mod',*rule['markers']]),'managed local source registration missing')
        declarations=re.findall(r'^module\s+(\S+)\s*$',(where/'go.mod').read_text(),re.M)
        e.require(declarations==[module['name']],'local source declares a different module identity')
        record={'module':module['name'],'requested_version':module['requested_version'],'replacement':module['replacement'],
            'source_root':root,'declared_module':declarations[0],'go_mod_sha256':relative['go.mod']['sha256'],
            'archive_sha256':archive['archive_sha256'],'files':sorted(actual.values(),key=lambda x:x['path'])}
        if module['name']=='github.com/goodrain/rainbond-oam':
            value=json.loads((where/'UPSTREAM_PROVENANCE.json').read_bytes());provenance(value,rule,relative);record['upstream_provenance']=value
            record['upstream_provenance_sha256']=relative['UPSTREAM_PROVENANCE.json']['sha256']
        record['files_sha256']=e.sha(e.canonical(record['files']));record['package_census']=census(module['name'],root,rows,actual)
        record['package_census_sha256']=e.sha(e.canonical(record['package_census']));result[module['name']]=record
    return result


def verify(info,receipt):
    modules=e.local_go_modules(info);records=receipt.get('local_sources',{})
    if not modules:e.require(not records,'unrequested local source proof');return True
    archive=receipt.get('source_archive',{});files=archive.get('files',[])
    e.require(archive.get('kind')=='rainbond-exact-git-source-archive'and archive.get('schema_version')==1
        and archive.get('source_commit')==receipt.get('binding',{}).get('source_commit')and archive.get('source_tree')==receipt.get('source_tree')
        and receipt.get('binding',{}).get('buildinfo_sha256')==info['raw_buildinfo_sha256']and e.SHA256.fullmatch(archive.get('archive_sha256',''))
        and 0<archive.get('archive_bytes',0)<=e.MAX_ROOT and archive.get('file_count')==len(files)>0 and len(files)<=200000
        and archive.get('files_sha256')==e.sha(e.canonical(files)),'same-producer exact source archive proof missing')
    e.require(all(path(f['path'])and f.get('mode')in('100644','100755')and e.SHA256.fullmatch(f.get('sha256',''))
        and re.fullmatch('[a-f0-9]{40}',f.get('git_blob_sha1',''))and type(f.get('bytes'))is int and 0<=f['bytes']<=e.MAX_FILE for f in files)
        and sum(f['bytes']for f in files)==archive.get('files_bytes')and archive['files_bytes']<=e.MAX_ROOT
        and tree_hash(files)==archive['source_tree']and commit_tree(archive.get('git_commit_object'),archive['source_commit'])==archive['source_tree'],
        'full source file/hash/tree/commit closure differs')
    names={m['name']for m in modules};e.require(len(names)==len(modules)and set(records)==names,'local source module coverage missing or extra')
    all_files={f['path']:f for f in files};rows=receipt['packages']
    local_packages={r['module']['path']for r in rows if r.get('module',{}).get('effective_path','').startswith(('./','../','/'))}
    e.require(local_packages==names,'local package inventory does not match actual binary local modules')
    for module in modules:
        rule=identity(module);record=records[module['name']];root=rule['replacement'][2:];selected=sorted((f for f in files if f['path'].startswith(root+'/')),key=lambda x:x['path'])
        e.require(record.get('module')==module['name']and record.get('requested_version')==module['requested_version']and record.get('replacement')==module['replacement']
            and record.get('source_root')==root and record.get('declared_module')==module['name']and record.get('archive_sha256')==archive['archive_sha256']
            and selected and record.get('files')==selected and record.get('files_sha256')==e.sha(e.canonical(selected)),'managed local file inventory differs')
        relative={f['path'][len(root)+1:]:f for f in selected}
        e.require(all(name in relative for name in['go.mod',*rule['markers']])and record.get('go_mod_sha256')==relative['go.mod']['sha256'],'managed local source registration incomplete')
        if module['name']=='github.com/goodrain/rainbond-oam':
            value=record.get('upstream_provenance',{});provenance(value,rule,relative)
            e.require(relative['UPSTREAM_PROVENANCE.json']['sha256']==record.get('upstream_provenance_sha256'),'managed provenance file binding missing')
        expected=census(module['name'],root,rows,all_files)
        e.require(record.get('package_census')==expected and record.get('package_census_sha256')==e.sha(e.canonical(expected)),'local compiled package/file census differs')
    return True

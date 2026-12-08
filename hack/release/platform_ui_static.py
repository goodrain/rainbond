"""Positive coverage for the sealed scratch /dist UI carrier; no scan waiver."""
import json
from pathlib import Path, PurePosixPath
import re
import tarfile

import platform_scan_evidence as e

# Reviewed Dockerfile: node compile stage, then exactly FROM scratch and
# COPY --from=compile /app/dist /dist. Source commits may advance independently.
RECIPE_SHA256='dab7c3ffddbccc21327b040ef83bc17044f0fdd9dcc399b644905be3243d2467'
DIGEST=re.compile(r'sha256:[a-f0-9]{64}\Z')
ASSETS={'.html','.htm','.js','.css','.map','.json','.svg','.png','.jpg','.jpeg','.gif','.ico','.webp','.avif',
        '.woff','.woff2','.ttf','.eot','.otf','.txt','.xml','.webmanifest','.mp3','.mp4','.ogg','.wav'}
DEFAULT_PATH=['PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin']
HEADER_BYTES=512


def packed_header(header):
    # Only inspect the bounded format header. Font/image container payloads may
    # legitimately contain compressed data; never search their bodies for magic.
    if header.startswith((b'PK\x03\x04',b'PK\x05\x06',b'PK\x07\x08',b'\x1f\x8b',b'\xfd7zXZ\x00',
        b'7z\xbc\xaf\x27\x1c',b'Rar!\x1a\x07',b'\x28\xb5\x2f\xfd',b'\x04\x22\x4d\x18',b'\x02\x21\x4c\x18',
        b'!<arch>\n',b'MSCF',b'\xed\xab\xee\xdb',b'070701',b'070702',b'070707',b'\xc7\x71',b'\x71\xc7')):return True
    if header[:3]==b'BZh'and header[3:4]in b'123456789'and header[4:10]in(b'1AY&SY',b'\x17rE8P\x90'):return True
    if len(header)==HEADER_BYTES:
        # USTAR's signature starts at257. Validate the entire first block's
        # checksum/fields, including V7 TAR without that signature, so a static
        # asset containing the text "ustar" at that offset is not rejected.
        try:tarfile.TarInfo.frombuf(header,'utf-8','surrogateescape')
        except tarfile.HeaderError:return False
        return True
    return False


def native_part(proof,subject,read):
    ref=proof['native_parts']['rainbond-ui/'+subject['architecture']];body=read(ref)
    e.require(len(body)==ref['size']and e.sha(body)==ref['sha256'],'UI original native source receipt differs')
    return json.loads(body)


def source(subject,part,producer):
    e.require(subject.get('role')=='rainbond-ui'and subject.get('architecture')in('amd64','arm64')
        and re.fullmatch('[a-f0-9]{40}',subject.get('source_commit',''))
        and DIGEST.fullmatch(subject.get('native_digest',''))and subject.get('image','').endswith('@'+subject['native_digest']),
        'exact native UI subject required')
    e.require(part.get('kind')=='rainbond-platform-native-part'and part.get('producer')==producer
        and part.get('component')=='ui'and part.get('source_repository')=='goodrain/rainbond-ui'
        and part.get('source_commit')==subject['source_commit']and part.get('role')=='rainbond-ui'and part.get('architecture')==subject['architecture']
        and part.get('checkout')=={'kind':'git','repository':'https://github.com/goodrain/rainbond-ui','commit':subject['source_commit']}
        and part.get('actual_dockerfile_sha256')==RECIPE_SHA256 and part.get('original_dockerfile_sha256')==RECIPE_SHA256,
        'same-producer sealed scratch UI Dockerfile/source receipt required')


def collect_inventory(subject,entries,root):
    files=[]
    for row in entries:
        if row['type']!='file':continue
        with (Path(root)/row['path']).open('rb')as stream:header=stream.read(HEADER_BYTES)
        files.append({'path':row['path'],'sha256':row['sha256'],'bytes':row['bytes'],'header_hex':header.hex()})
    return {'schema_version':1,'kind':'rainbond-ui-static-files','subject':subject,'files':files}


def physical(subject,entries,inventory):
    e.require(inventory.get('schema_version')==1 and inventory.get('kind')=='rainbond-ui-static-files'
        and inventory.get('subject')==subject and isinstance(entries,list)and 0<len(entries)<=250001,
        'complete UI physical inventory required')
    files={};seen=set()
    for row in entries:
        name=row.get('path');kind=row.get('type');mode=row.get('archive_mode','')
        e.require(isinstance(name,str)and name not in seen and re.fullmatch('[0-7]{4}',mode)
            and kind in('file','directory')and int(mode,8)&0o7000==0,'UI links, special modes or duplicate paths are forbidden');seen.add(name)
        if name=='.':e.require(kind=='directory','UI root must be a directory');continue
        e.require(e.relative(name)==name and(name=='dist'or name.startswith('dist/'))
            and not any(p in('node_modules','site-packages','.git')for p in PurePosixPath(name).parts),
            'UI carrier contains data outside the static dist scope')
        if kind=='directory':continue
        e.require(int(mode,8)&0o111==0 and PurePosixPath(name).suffix.lower()in ASSETS
            and PurePosixPath(name).name not in('package.json','yarn.lock','package-lock.json')
            and e.SHA256.fullmatch(row.get('sha256',''))and type(row.get('bytes'))is int and 0<=row['bytes']<=e.MAX_FILE,
            'UI executable or unexpected package footprint')
        files[name]=row
    rows=inventory.get('files')
    e.require(isinstance(rows,list)and len(rows)==len(files)>1 and len({r['path']for r in rows})==len(rows)
        and {r['path']for r in rows}==set(files)and 'dist/index.html'in files and files['dist/index.html']['bytes']>0
        and any(n.endswith('.js')and r['bytes']>0 for n,r in files.items()),'UI static file coverage is incomplete')
    for row in rows:
        actual=files[row['path']]
        e.require(row.get('sha256')==actual['sha256']and row.get('bytes')==actual['bytes'],'UI static file identity differs')
        try:header=bytes.fromhex(row.get('header_hex',''))
        except (TypeError,ValueError):raise ValueError('UI physical header invalid')from None
        e.require(len(header)==min(HEADER_BYTES,actual['bytes'])and not header.startswith((b'\x7fELF',b'MZ',b'#!',b'\xcf\xfa\xed\xfe',b'\xfe\xed\xfa\xcf',b'\xca\xfe\xba\xbe',b'\x00asm')),
            'UI native/script executable footprint or truncated physical header')
        e.require(not packed_header(header),'UI unexpected packed/archive carrier')


def report(body,execution,subject,kind,input_sha256,config):
    e.require(isinstance(body,bytes)and 0<len(body)<=32*1024**2 and type(execution.get('exit_code'))is int
        and execution['exit_code']==0 and execution.get('scanner_version')=='0.77.0'
        and execution.get('raw_sha256')==e.sha(body)and execution.get('native_digest')==subject['native_digest']
        and execution.get('config_digest')==subject['config_digest']and execution.get('input_sha256')==input_sha256
        and e.SHA256.fullmatch(input_sha256 or''),'successful scanner execution/input/raw binding required')
    value=json.loads(body);e.exportable(value)
    e.require(isinstance(value,dict)and value.get('SchemaVersion')==2 and value.get('Trivy',{}).get('Version')=='0.77.0'
        and value.get('ReportID')and value.get('CreatedAt')and value.get('ArtifactName')==execution.get('target')
        and isinstance(execution.get('target'),str)and bool(execution['target'])
        and not any(value.get(k)for k in('Error','Errors','Fatal','ScanError')),'complete actual Trivy report required')
    e.require('Results'not in value or isinstance(value['Results'],list)and not value['Results'],
        'unexpected UI package/finding footprint; raw HIGH/CRITICAL or malformed results cannot be waived')
    metadata=value.get('Metadata',{})
    e.require(isinstance(metadata,dict)and not metadata.get('OS'),'UI has an unexpected OS/EOSL footprint')
    if kind=='image':
        image=metadata.get('ImageConfig',{})
        e.require(value.get('ArtifactType')=='container_image'and DIGEST.fullmatch(value.get('ArtifactID',''))
            and metadata.get('ImageID')==subject['config_digest']and isinstance(image,dict)
            and all(image.get(k)==config.get(k)for k in('os','architecture','rootfs','config')),
            'UI raw ImageID/native configuration differs')
    else:e.require(value.get('ArtifactType')=='filesystem','UI actual physical-rootfs report required')
    return True


def verify(subject,part,producer,config_body,entries,inventory,reports,executions,*,archive_sha256,merged_tar_sha256):
    source(subject,part,producer)
    e.require('sha256:'+e.sha(config_body)==subject['config_digest'],'UI original OCI config bytes differ')
    config=json.loads(config_body);manifest=subject['manifest'];descriptor=manifest.get('config',{})
    e.require(manifest.get('schemaVersion')==2 and descriptor.get('digest')==subject['config_digest']
        and descriptor.get('size')==len(config_body)and len(manifest.get('layers',[]))==1
        and config.get('os')=='linux'and config.get('architecture')==subject['architecture']
        and config.get('rootfs',{}).get('type')=='layers'and len(config['rootfs'].get('diff_ids',[]))==1
        and DIGEST.fullmatch(config['rootfs']['diff_ids'][0]),'single-layer native scratch UI configuration required')
    runtime=config.get('config',{})
    # BuildKit's observed scratch defaults are inert without an entrypoint.
    e.require(isinstance(runtime,dict)and runtime.get('Env')in(None,[],DEFAULT_PATH)and runtime.get('WorkingDir')in(None,'','/')
        and runtime.get('Labels',{}).get('org.opencontainers.image.revision')==subject['source_commit']
        and not any(runtime.get(k)for k in('Cmd','Entrypoint','User','Shell','Healthcheck','ExposedPorts','Volumes','OnBuild')),
        'UI scratch asset carrier has unexpected runtime configuration')
    physical(subject,entries,inventory)
    e.require(set(reports)==set(executions)=={'image','physical-rootfs'},'both original UI scans required')
    for kind,digest in [('image',archive_sha256),('physical-rootfs',merged_tar_sha256)]:
        report(reports[kind],executions[kind],subject,kind,digest,config)
    return True

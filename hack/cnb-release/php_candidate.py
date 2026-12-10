#!/usr/bin/env python3
"""Build and scan one audited PHP OCI candidate before authenticated publication."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time

import php_header_vex
import php_repair
import php_smoke_scan

DIGEST = re.compile(r'sha256:[a-f0-9]{64}')


def canonical(value):return json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()

def _sha(value):return hashlib.sha256(canonical(value)).hexdigest()

def checked(command, *, environment=None):
    return php_repair.checked(command,environment=environment)


def _contract(lock):
    if not isinstance(lock,dict) or not re.fullmatch(r'[a-f0-9]{16}',lock.get('snapshot','')):
        raise ValueError('PHP candidate requires the complete immutable dependency lock')
    content=copy.deepcopy(lock);snapshot=content.pop('snapshot')
    if _sha(content)[:16]!=snapshot:raise ValueError('PHP dependency snapshot checksum differs from its full lock')
    php=lock.get('php',{})
    if not isinstance(php,dict):raise ValueError('invalid PHP dependency metadata')
    builder=php_header_vex.canonical_reference(php.get('builder'))
    audited=builder==php_repair.BASE_IMAGE
    repair=php.get('repair')
    if repair is None:
        if audited:raise ValueError('the audited vulnerable PHP Builder requires its exact repair')
        return None
    if (not audited or not isinstance(repair,dict) or php.get('architectures')!=['amd64']
            or repair.get('recipe_version')!=php_repair.RECIPE_VERSION
            or repair.get('recipe_sha256')!=php_repair.file_sha(php_repair.HERE/'php-remediation.json')
            or not isinstance(repair.get('go_image'),str) or not php_repair.COMPILER.fullmatch(repair['go_image'])):
        raise ValueError('PHP candidate differs from the exact audited base/recipe/compiler contract')
    import capabilities
    capabilities.image_provenance(lock,'php_builder')
    recipe=php_repair.load_recipe()
    return {'repair':copy.deepcopy(repair),'recipe':recipe}


def _noop(lock):
    return {'schema_version':1,'snapshot':lock['snapshot'],'upstream_builder':lock['php']['builder'],'repair_required':False}


def _directory(path):
    if path.is_symlink() or not path.is_dir():raise ValueError('PHP candidate directory is missing or linked')


def _layout(work):
    for path in (work,work/'repair',work/'repair/oci',work/'repair/oci/blobs',work/'repair/oci/blobs/sha256'):_directory(path)
    return work/'repair/oci'


def _blob(layout,descriptor):
    if (not isinstance(descriptor,dict) or not isinstance(descriptor.get('digest'),str)
            or not DIGEST.fullmatch(descriptor['digest']) or type(descriptor.get('size')) is not int):
        raise ValueError('invalid fixed PHP OCI descriptor')
    path=layout/'blobs/sha256'/descriptor['digest'].split(':')[1]
    if path.is_symlink() or not path.is_file():raise ValueError('PHP OCI blob is missing or linked')
    if path.stat().st_size!=descriptor['size'] or php_repair.file_sha(path)!=descriptor['digest'].split(':')[1]:
        raise ValueError('PHP OCI blob differs from its immutable digest/size')
    return path


def _full_provenance(evidence,contract):
    repair=contract['repair'];recipe=contract['recipe'];targets=[r['image_path'] for r in recipe['targets']]
    if (not isinstance(evidence,dict) or evidence.get('complete') is not True or evidence.get('architecture')!='amd64'
            or evidence.get('base_image')!=php_repair.BASE_IMAGE or evidence.get('compiler_image')!=repair['go_image']
            or evidence.get('recipe_version')!=repair['recipe_version'] or evidence.get('recipe_sha256')!=repair['recipe_sha256']
            or evidence.get('recipe_canonical_sha256')!=php_repair.RECIPE_CANONICAL_SHA256
            or not isinstance(evidence.get('selected_targets'),list) or len(evidence['selected_targets'])!=37
            or set(evidence['selected_targets'])!=set(targets)):
        raise ValueError('PHP provenance must cover all 37 targets for this exact recipe/compiler')
    expected={(r['source_url'],r['source_commit']) for r in recipe['targets']}
    sources=evidence.get('sources')
    if (not isinstance(sources,list) or len(sources)!=len(expected)
            or any(not isinstance(r,dict) for r in sources)
            or {(r.get('source_url'),r.get('source_commit')) for r in sources}!=expected):
        raise ValueError('PHP candidate source records do not match the complete audited source set')


def verify_layout(work,evidence,contract):
    _full_provenance(evidence,contract)
    layout=_layout(work)
    index_path=layout/'index.json'
    if index_path.is_symlink():raise ValueError('PHP OCI index must not be linked')
    index=json.loads(index_path.read_text())
    if not isinstance(index,dict) or index.get('schemaVersion')!=2 or not isinstance(index.get('manifests'),list) or len(index['manifests'])!=1:
        raise ValueError('PHP candidate requires exactly one immutable native OCI image')
    descriptor=index['manifests'][0]
    manifest=json.loads(_blob(layout,descriptor).read_text())
    if manifest.get('schemaVersion')!=2 or not isinstance(manifest.get('layers'),list) or not manifest['layers']:
        raise ValueError('PHP candidate image manifest is incomplete')
    config=json.loads(_blob(layout,manifest.get('config')).read_text())
    if (config.get('architecture')!='amd64' or config.get('os')!='linux'
            or len(config.get('rootfs',{}).get('diff_ids',[]))!=len(manifest['layers'])):
        raise ValueError('PHP candidate config differs from the native image and layer inventory')
    for layer in manifest['layers']:_blob(layout,layer)
    label=json.loads(config.get('config',{}).get('Labels',{}).get('io.rainbond.php-remediation','null'))
    embedded={key:value for key,value in evidence.items() if key not in ('image','layers')}
    if label!=embedded:raise ValueError('PHP OCI embedded provenance differs from its exact build evidence')
    if php_header_vex.canonical_reference(evidence.get('image')).rsplit('@',1)[1]!=descriptor['digest']:
        raise ValueError('PHP candidate provenance image differs from its OCI manifest')
    return descriptor['digest']


def _verify_capabilities(config,lock):
    import capabilities
    value=capabilities.read_config(config,identity=lock,architecture='amd64')
    if (value.get('schema_version')!=2 or value.get('image_role')!='php_builder'
            or value.get('upstream')!=capabilities.image_provenance(lock,'php_builder')):
        raise ValueError('PHP candidate capabilities must bind the exact upstream sources')
    _paired_build_id(value,lock)
    languages=value.get('languages',{})
    if set(languages)!={'php'} or not languages['php']:
        raise ValueError('PHP candidate capabilities must describe its actual PHP language')
    entries=languages['php'];selected=[entry['version'] for entry in entries if entry['default']]
    policy=lock['policy'];preferred=policy['defaults']['php']
    if len(selected)!=1 or (preferred in {entry['version'] for entry in entries} and selected[0]!=preferred):
        raise ValueError('PHP candidate capability default differs from the locked policy')
    eligible=policy.get('default_eligibility',{}).get('php')
    if eligible is not None and selected[0] not in eligible:
        raise ValueError('PHP candidate capability default is not eligible under the locked policy')
    return value


def _paired_build_id(value,lock):
    import capabilities
    paired=value.get('paired_run',{})
    prefix=lock['release'].removeprefix('v').removesuffix('-release')+'-cnb.'+lock['snapshot']+'.'
    tag=paired.get('tag') if isinstance(paired,dict) else None
    if not isinstance(tag,str) or not tag.startswith(prefix):
        raise ValueError('PHP paired Run must use the exact preparation candidate tag')
    build_id=tag[len(prefix):]
    if (not re.fullmatch(r'[a-zA-Z0-9_.-]{1,40}',build_id)
            or paired.get('reference')!=capabilities.paired_run_reference(lock,'php_builder',build_id)
            or paired.get('digest')!=lock['php']['run'].rsplit('@',1)[1]):
        raise ValueError('PHP paired Run must bind its safe build-id and unchanged upstream digest')
    return build_id


def _publication_target(lock,build_id):
    tag=lock['release'].removeprefix('v').removesuffix('-release')+'-cnb.'+lock['snapshot']+'.'+build_id
    return lock['registry'].rstrip('/')+'/builder-jammy-full:'+tag


def label_candidate(lock,work,evidence,environment,build_id):
    """Label the repaired local OCI image before its first final-image scan."""
    import capabilities
    import inventory
    import release
    provenance=capabilities.image_provenance(lock,'php_builder')
    paired_run=capabilities.paired_run_reference(lock,'php_builder',build_id)
    work=Path(work);archive=work/'capability-rootfs.tar';root=work/'capability-metadata'
    if archive.exists() or archive.is_symlink() or root.exists() or root.is_symlink():
        raise ValueError('PHP capability metadata must be freshly exported')
    try:
        checked(['crane','export',evidence['image'],archive],environment=environment)
        release.extract_metadata(archive,root)
    finally:
        archive.unlink(missing_ok=True)
    roots={'amd64-php':root};manifest=inventory.inspect_roots(roots)
    preferred=lock['policy']['defaults']['php'];declared=None
    if preferred not in {entry['version'] for entry in manifest['languages']['php']}:
        declared=release.declared_builder_defaults(roots,manifest)
    languages=release.apply_defaults(manifest['languages'],{'php':preferred},declared=declared,
        architectures=manifest['language_architectures'],eligible=lock['policy'].get('default_eligibility'))
    defaults={'php':next(entry['version'] for entry in languages['php'] if entry['default'])}
    value=capabilities.generate('amd64-php',root,lock,defaults,schema_version=2,provenance=provenance,paired_run=paired_run)
    digest=capabilities.label_layout(_layout(work),value)
    target=evidence['image'].split('@',1)[0]
    checked(['crane','push',_layout(work),target],environment=environment)
    if checked(['crane','digest',target],environment=environment).strip()!=digest:
        raise ValueError('labeled PHP candidate differs from its final OCI manifest')
    evidence['image']=target+'@'+digest
    (work/'repair/provenance.json').write_bytes(canonical(evidence))
    return evidence


def _scan_result(scan,image_digest):
    if (not isinstance(scan,dict) or scan.get('blocking')!=[] or scan.get('child_digest')!=image_digest
            or scan.get('architecture')!='amd64' or not isinstance(scan.get('image'),str)
            or php_header_vex.canonical_reference(scan['image']).rsplit('@',1)[1]!=image_digest):
        raise ValueError('PHP candidate has incomplete or blocking strict scan evidence')


def prepared_record(lock,evidence,work,scan):
    contract=_contract(lock)
    if contract is None:raise ValueError('a no-op PHP dependency cannot create a repair record')
    manifest=verify_layout(Path(work),evidence,contract);_scan_result(scan,manifest)
    layout=_layout(Path(work));index=json.loads((layout/'index.json').read_text())
    image=json.loads(_blob(layout,index['manifests'][0]).read_text())
    value=_verify_capabilities(json.loads(_blob(layout,image['config']).read_text()),lock)
    return {'schema_version':1,'snapshot':lock['snapshot'],'lock_sha256':_sha(lock),'build_id':_paired_build_id(value,lock),
            'upstream_builder':lock['php']['builder'],'repair_required':True,'repair':contract['repair'],
            'complete':True,'selected_targets':copy.deepcopy(evidence['selected_targets']),'image':evidence['image'],
            'evidence_sha256':php_repair.file_sha(Path(work)/'repair/provenance.json'),
            'scanned_manifest_digest':manifest,'layout_index_sha256':php_repair.file_sha(Path(work)/'repair/oci/index.json'),
            'scan_sha256':php_repair.file_sha(Path(work)/'scan/classification.json')}


def prepare(lock,work_dir,build_id):
    contract=_contract(lock)
    if contract is None:return _noop(lock)
    import capabilities
    capabilities.paired_run_reference(lock,'php_builder',build_id)
    if php_smoke_scan.native_architecture()!='amd64':raise ValueError('audited PHP candidate must be prepared on native Linux amd64')
    work=Path(work_dir)
    if work.is_symlink() or (work.exists() and (not work.is_dir() or any(work.iterdir()))):
        raise ValueError('PHP candidate work directory must be fresh and empty')
    work.mkdir(parents=True,exist_ok=True,mode=0o700)
    runtime=work/'.runtime';runtime.mkdir(mode=0o700);auth=runtime/'auth';auth.mkdir(mode=0o700)
    (auth/'config.json').write_text('{"auths":{}}\n')
    environment=dict(os.environ,DOCKER_CONFIG=str(auth.resolve()))
    registry=None
    try:
        with (runtime/'registry.log').open('w') as log:
            registry=subprocess.Popen(['registry','-port=0'],env=environment,stdout=log,stderr=subprocess.STDOUT,text=True)
            port=None
            for _ in range(100):
                match=re.search(r'serving on port ([0-9]+)',(runtime/'registry.log').read_text()[:65536])
                if match:port=int(match.group(1));break
                if registry.poll() is not None:break
                time.sleep(0.1)
            if port is None or not 1<=port<=65535:raise ValueError('private PHP candidate registry failed to start')
            address='127.0.0.1:'+str(port);php_smoke_scan._ready(address)
            evidence=php_repair.build(contract['repair']['go_image'],work/'repair',address+'/cnb/php:candidate')
            label_candidate(lock,work,evidence,environment,build_id)
            manifest=verify_layout(work,evidence,contract)
            scan=php_header_vex.scan_image(lock['scanner'],evidence['image'],'amd64',work/'scan',allow_derived=True)
            _scan_result(scan,manifest)
            record=prepared_record(lock,evidence,work,scan)
            (work/'prepared.json').write_bytes(canonical(record))
            return record
    finally:
        try:php_smoke_scan._stop_registry(registry)
        finally:
            for directory in (runtime,work/'repair/auth',work/'scan/auth'):shutil.rmtree(directory,ignore_errors=True)


def publish(lock,work_dir,target):
    contract=_contract(lock)
    if contract is None:return _noop(lock)
    if not isinstance(target,str) or not php_repair.TARGET.fullmatch(target) or '..' in target:
        raise ValueError('PHP publication requires the exact explicit candidate registry/repository:tag')
    work=Path(work_dir);_layout(work)
    for path in (work/'prepared.json',work/'repair/provenance.json',work/'scan/classification.json'):
        if path.is_symlink() or not path.is_file():raise ValueError('PHP candidate evidence is missing or linked')
    evidence=json.loads((work/'repair/provenance.json').read_text())
    scan=json.loads((work/'scan/classification.json').read_text())
    expected=prepared_record(lock,evidence,work,scan)
    if target!=_publication_target(lock,expected['build_id']):
        raise ValueError('PHP Builder publication target differs from its paired Run build-id')
    record=json.loads((work/'prepared.json').read_text())
    if record!=expected:raise ValueError('PHP candidate lock/recipe/layout/complete scan evidence changed before publication')
    manifest=expected['scanned_manifest_digest']
    try:existing=checked(['crane','digest',target]).strip()
    except RuntimeError as error:
        if not any(token in str(error) for token in ('MANIFEST_UNKNOWN','NAME_UNKNOWN','404')):raise
        checked(['crane','push',work/'repair/oci',target])
    else:
        if existing!=manifest:raise ValueError('refusing to overwrite a different PHP candidate image')
    actual=checked(['crane','digest',target]).strip()
    if actual!=manifest:raise ValueError('published PHP candidate differs from its pre-authentication scanned manifest')
    result={key:copy.deepcopy(record[key]) for key in ('schema_version','snapshot','upstream_builder','repair_required','repair','complete','selected_targets','evidence_sha256')}
    result['image']=target+'@'+actual
    (work/'published.json').write_bytes(canonical(result))
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['prepare','publish'])
    for name in ('lock','work-dir','output'):parser.add_argument('--'+name,required=True)
    parser.add_argument('--target')
    parser.add_argument('--build-id',help='the unique preparation run/attempt identifier')
    args=parser.parse_args()
    if args.command=='prepare' and args.build_id is None:parser.error('prepare requires --build-id')
    lock=json.loads(Path(args.lock).read_text())
    result=prepare(lock,args.work_dir,args.build_id) if args.command=='prepare' else publish(lock,args.work_dir,args.target)
    Path(args.output).parent.mkdir(parents=True,exist_ok=True);Path(args.output).write_bytes(canonical(result))


if __name__=='__main__':main()

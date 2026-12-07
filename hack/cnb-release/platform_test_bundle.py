#!/usr/bin/env python3
"""Assemble an isolated test bundle from fixed, already verified local inputs."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tarfile

import buildkit_proof

ARCHES=('amd64','arm64')
PROOF_SHA256='3fdc42093e71fd4d3ec8275e584139afb950586496bc36e3ec81f846b4b1de7c'
FRESH={'rainbond','rainbond-ui','rainbond-operator','rbd-api','rbd-chaos','rbd-worker','rbd-init-probe','rbd-mq'}
SHA=re.compile(r'[a-f0-9]{64}')
IMAGE=re.compile(r'[a-z0-9][a-z0-9.:-]*/[a-z0-9._/-]+:[A-Za-z0-9_][A-Za-z0-9_.-]*@sha256:[a-f0-9]{64}')


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb')as stream:
        for chunk in iter(lambda:stream.read(1024**2),b''):h.update(chunk)
    return h.hexdigest()


def regular(path):
    path=Path(path)
    for member in (path,*path.parents):
        if member.is_symlink():raise ValueError('linked bundle input rejected')
    if not path.is_file():raise ValueError('bundle input must be a regular file')
    return path


def read_fixed(item,limit=8*1024*1024):
    path=regular(item['path'])
    if not SHA.fullmatch(item.get('sha256','')) or sha(path)!=item['sha256']:raise ValueError('fixed input SHA256 mismatch')
    if path.stat().st_size>limit:raise ValueError('metadata exceeds its bound')
    return path.read_bytes()


def verify_source_records(sources):
    git_sources={'rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart'}
    sdk={'provider':'gitee','origin_commit':None,'origin_url':'https://gitee.com/zhangsetsail/appstore-sdk-python/repository/archive/python3.tar.gz',
         'archive_sha256':'e559a63078ec4837e5a85cec9ddd771f764a9fa746ef4ce7fde1ca08b3bf8dd2','archive_bytes':480415}
    if (not isinstance(sources,dict)or set(sources)!=git_sources|{'appstore-sdk-python'}
            or any(not isinstance(sources[k],str)or not re.fullmatch(r'[a-f0-9]{40}',sources[k])for k in git_sources)
            or sources['appstore-sdk-python']!=sdk):
        raise ValueError('five exact Git commits and the original Gitee SDK archive identity required')



def verify_contract(published,cnb,manifest_sha):
    snapshot=cnb.get('snapshot')
    producer_bound_sha=manifest_sha
    mode=cnb.get('offline_continuation',{}).get('input_contract_mode','test')
    if mode not in('test','production'):raise ValueError('unknown offline input contract mode')
    if cnb.get('offline_continuation'):
        import offline_continuation
        original=offline_continuation.verify_projection(cnb)
        producer_bound_sha=hashlib.sha256(original).hexdigest()
    if not isinstance(snapshot,str) or not re.fullmatch(r'[a-f0-9]{16}',snapshot):raise ValueError('missing immutable CNB snapshot')
    normal_view=published.get('kind')=='rainbond-offline-platform-view'
    if normal_view:
        import offline_platform_view
        offline_platform_view.verify(published)
    if (published.get('schema_version')!=(2 if normal_view else 1) or (published.get('test_only')is not True if mode=='test'else published.get('test_only')is True)
            or published.get('cnb_snapshot')!=snapshot or published.get('cnb_manifest_sha256')!=producer_bound_sha
            or not re.fullmatch(r'dev-cnb-'+snapshot+r'-[0-9]+[.][0-9]+'if mode=='test'else r'v[0-9]+[.][0-9]+[.][0-9]+-release',published.get('tag',''))):
        raise ValueError('test image provenance must bind this exact CNB manifest and a unique dev tag')
    sources={name:origin['commit']for name,origin in published['source_origins'].items()if origin['kind']=='git'}if normal_view else published.get('sources',{})
    expected_sources={'rainbond','rainbond-console','rainbond-ui','rainbond-operator','rainbond-chart','appstore-sdk-python'}
    if normal_view:
        if any(not re.fullmatch(r'[a-f0-9]{40}',value)for value in sources.values()):raise ValueError('all actual Git commits must be fixed')
    else:verify_source_records(sources)
    images=published.get('images')
    if not isinstance(images,dict) or set(images)!=FRESH:raise ValueError('the complete eight fresh platform images are required')
    for name,row in images.items():
        image=row.get('image','');tag=image.split('@')[0].rsplit(':',1)[-1]
        if not IMAGE.fullmatch(image) or tag!=published['tag'] or not image.split('@')[0].rsplit('/',1)[-1].startswith(name+':'):
            raise ValueError('platform image must use the exact unique test tag')
        children=row.get('children')
        if not isinstance(children,dict) or set(children)!=set(ARCHES):raise ValueError('every platform image requires both actual native children')
        for arch,child in children.items():
            if not IMAGE.fullmatch(child) or child.rsplit('@',1)[-1]==image.rsplit('@',1)[-1]:raise ValueError('platform native child must be a fixed single child manifest')
        owner='rainbond-console' if name=='rainbond' else 'rainbond-ui' if name=='rainbond-ui' else 'rainbond-operator' if name=='rainbond-operator' else 'rainbond'
        if row.get('source_commit')!=sources[owner]:raise ValueError('platform source commit must match its actual fixed repository')
    if cnb.get('schema_version')!=1 or not re.fullmatch(r'v[0-9]+[.][0-9]+[.][0-9]+-release',cnb.get('release','')):
        raise ValueError('consume the original internal CNB descriptor unchanged')
    if cnb.get('smoke_architectures')!=list(ARCHES):raise ValueError('both actual CNB native smoke gates must pass')
    if hashlib.sha256(Path(buildkit_proof.__file__).read_bytes()).hexdigest()!=PROOF_SHA256:raise ValueError('frozen production Ready validator changed')
    buildkit_proof.verify_ready(cnb)
    required_roles={'builder','run','php_builder','php_run','buildkit'}
    if set(cnb.get('images',{}))!=required_roles or any(not IMAGE.fullmatch(ref) for ref in cnb['images'].values()):
        raise ValueError('the complete five fixed CNB role images are required')
    scope=cnb.get('image_architectures',{})
    if set(scope)!=required_roles or any(scope.get(role)!=(['amd64'] if role=='php_builder' else list(ARCHES)) for role in required_roles):
        raise ValueError('CNB image architecture inventory must match the actual audited release')
    packages=cnb.get('packages',[])
    if len(packages)!=3 or {(p.get('kind'),p.get('architecture')) for p in packages}!={('dependencies','amd64'),('dependencies','arm64'),('images','all')}:
        raise ValueError('exactly both native dependency packages and the full CNB image archive are required')
    for package in packages:
        name=package.get('name','')
        if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}',name) or '..' in name
                or not name.endswith(('.tar.gz','.tar.zst')) or not SHA.fullmatch(package.get('sha256',''))):
            raise ValueError('unsafe or unverified CNB resource package')
    return published['tag']


def verify_elf(path,arch):
    data=regular(path).read_bytes()[:20]
    if data[:6]!=b'\x7fELF\x02\x01' or int.from_bytes(data[18:20],'little')!={'amd64':62,'arm64':183}[arch]:
        raise ValueError('installer/verifier must be a matching native ELF')


def safe_name(name):
    path=PurePosixPath(name)
    if path.is_absolute() or '..' in path.parts or '\\' in name or not path.parts:raise ValueError('unsafe test bundle path')
    return str(path)



def verify_oci_tar(stream,expected,arch):
    seen=set();blobs={};small={};root_index=None;layout=None
    with tarfile.open(fileobj=stream,mode='r|') as archive:
        for member in archive:
            name=safe_name((member.name[2:]if member.name.startswith('./')else member.name))
            if name in seen:raise ValueError('duplicate OCI archive member')
            seen.add(name)
            if member.isdir():continue
            if not member.isfile():raise ValueError('OCI archive links/special files are forbidden')
            if name not in ('index.json','oci-layout') and not re.fullmatch(r'blobs/sha256/[a-f0-9]{64}',name):
                raise ValueError('unexpected OCI archive path')
            source=archive.extractfile(member);checksum=hashlib.sha256();captured=[];count=0
            while True:
                data=source.read(1024*1024)
                if not data:break
                checksum.update(data);count+=len(data)
                if member.size<=4*1024*1024:captured.append(data)
            if count!=member.size:raise ValueError('truncated OCI member')
            content=b''.join(captured)
            if name=='index.json':root_index=json.loads(content)
            elif name=='oci-layout':layout=json.loads(content)
            else:
                digest='sha256:'+checksum.hexdigest()
                if name!='blobs/sha256/'+checksum.hexdigest():raise ValueError('OCI blob name differs from its actual content')
                blobs[digest]=count
                if captured:
                    try:small[digest]=json.loads(content)
                    except (ValueError,UnicodeDecodeError):pass
    if layout!={'imageLayoutVersion':'1.0.0'} or not isinstance(root_index,dict) or root_index.get('schemaVersion')!=2:
        raise ValueError('a complete real OCI layout is required')
    def metadata(desc):
        if blobs.get(desc.get('digest'))!=desc.get('size') or desc.get('digest') not in small:raise ValueError('missing OCI metadata blob')
        return small[desc['digest']]
    def image(desc,target_arch):
        manifest=metadata(desc)
        if manifest.get('schemaVersion')!=2 or not isinstance(manifest.get('layers'),list):raise ValueError('invalid OCI image manifest')
        config=metadata(manifest['config'])
        if config.get('os')!='linux' or config.get('architecture')!=target_arch:raise ValueError('actual OCI child config architecture differs')
        for layer in manifest['layers']:
            if blobs.get(layer.get('digest'))!=layer.get('size'):raise ValueError('a required platform layer is absent')
    visited=set()
    def closure(desc):
        obj=metadata(desc)
        if desc['digest'] in visited:return
        visited.add(desc['digest'])
        if isinstance(obj,dict) and isinstance(obj.get('manifests'),list):
            for child in obj['manifests']:closure(child)
        elif isinstance(obj,dict) and isinstance(obj.get('layers'),list) and isinstance(obj.get('config'),dict):
            metadata(obj['config'])
            for layer in obj['layers']:
                if blobs.get(layer.get('digest'))!=layer.get('size'):raise ValueError('an original index layer is absent')
            if isinstance(obj.get('subject'),dict):closure(obj['subject'])
        elif isinstance(obj,dict) and isinstance(obj.get('blobs'),list):
            for blob in obj['blobs']:
                if blobs.get(blob.get('digest'))!=blob.get('size'):raise ValueError('an original artifact blob is absent')
            if isinstance(obj.get('subject'),dict):closure(obj['subject'])
        else:raise ValueError('unsupported referenced OCI manifest')

    entries={}
    for desc in root_index.get('manifests',[]):
        annotation=desc.get('annotations',{});name=annotation.get('io.containerd.image.name') or annotation.get('org.opencontainers.image.ref.name')
        if not isinstance(name,str):raise ValueError('OCI image needs its actual import reference')
        name=name.split('@',1)[0]
        if name in entries:raise ValueError('duplicate OCI image import reference')
        entries[name]=desc
    if set(entries)!=set(expected):raise ValueError('the OCI archive must contain every fresh and baseline image exactly once')
    for name,record in expected.items():
        desc=entries[name];obj=metadata(desc);pinned=record['image'].rsplit('@',1)[-1]
        children={a:ref.rsplit('@',1)[-1] for a,ref in record['children'].items()}
        if 'manifests' in obj:
            rows=obj['manifests']
            actual={(r.get('platform',{}).get('os'),r.get('platform',{}).get('architecture'),r.get('digest')) for r in rows}
            wanted={('linux',a,d) for a,d in children.items()}
            if desc['digest']!=pinned or not wanted<=actual or (record.get('_exact_two',True) and (len(rows)!=2 or actual!=wanted)):
                raise ValueError('platform index differs from its fixed native children')
            closure(desc)
            for target_arch,child_digest in children.items():
                matches=[row for row in rows if row.get('digest')==child_digest and row.get('platform',{}).get('os')=='linux' and row.get('platform',{}).get('architecture')==target_arch]
                if not matches:raise ValueError('fixed native child is missing')
                image(matches[0],target_arch)
        else:raise ValueError('a complete platform archive must preserve the fixed two-child image index, not substitute a native-only tag')
    return True


def verify_oci_archive(path,expected,arch):
    process=subprocess.Popen(['zstd','-dc',str(path)],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    try:verify_oci_tar(process.stdout,expected,arch)
    except BaseException:
        process.terminate()
        try:process.wait(timeout=5)
        except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
        raise
    finally:process.stdout.close()
    error=process.stderr.read();status=process.wait()
    if status:raise ValueError('platform OCI decompression failed')


def selected_cnb_packages(cnb,arch):
    if arch not in ARCHES:raise ValueError('a supported native package architecture is required')
    selectors={('dependencies',arch),('images','all')}
    selected=[p for p in cnb['packages']if(p['kind'],p['architecture'])in selectors]
    if len(selected)!=2 or {(p['kind'],p['architecture'])for p in selected}!=selectors:raise ValueError('matching native dependencies and complete images packages are required')
    return selected


def verify_asset_set(assets,cnb,arch):
    names=[safe_name(a['name']) for a in assets]
    if len(names)!=len(set(names)):raise ValueError('duplicate test bundle file')
    required={'roi','verify-cnb','test-install.sh','cluster.yaml.example','README-test.txt','offline-packages/rainbond.tgz','offline-packages/install.sh',
              'offline-packages/rke2.linux-'+arch+'.tar.gz','offline-packages/rke2-images.linux-'+arch+'.tar.zst',
              'offline-packages/rke2-images-calico.linux-'+arch+'.tar.zst','offline-packages/sha256sum-'+arch+'.txt',
              'offline-packages/rainbond-images-'+arch+'.tar.zst'}
    selected=selected_cnb_packages(cnb,arch)
    required.update('offline-packages/'+p['name'] for p in selected)
    if not required<=set(names):raise ValueError('complete installer, platform, Kubernetes and CNB assets are required')
    opposite={'offline-packages/'+p['name']for p in cnb['packages']if p not in selected}
    if opposite&set(names):raise ValueError('a native test bundle must carry only its selected CNB dependency package')
    for item in assets:
        path=regular(item['path'])
        if not SHA.fullmatch(item.get('sha256','')) or sha(path)!=item['sha256']:raise ValueError('bundle asset SHA256 mismatch')
    lookup={a['name']:a for a in assets}
    for p in selected:
        if lookup['offline-packages/'+p['name']]['sha256']!=p['sha256']:raise ValueError('CNB package differs from the unchanged descriptor')
    for name in ('roi','verify-cnb'):verify_elf(lookup[name]['path'],arch)


def assemble(plan,output,architecture=None):
    if plan.get('kind')!='rainbond-platform-test-bundle-v1' or plan.get('test_only') is not True:raise ValueError('explicit isolated test bundle plan required')
    if not re.fullmatch(r'[a-f0-9]{40}',plan.get('roi_source_commit','')):raise ValueError('the unchanged ROI installer source commit must be fixed')
    published_bytes=read_fixed(plan['published']);cnb_bytes=read_fixed(plan['cnb_manifest'])
    published=json.loads(published_bytes);cnb=json.loads(cnb_bytes);tag=verify_contract(published,cnb,plan['cnb_manifest']['sha256'])
    architectures=plan.get('architectures')
    selected=(architecture,)if architecture is not None else ARCHES
    if not set(selected)<=set(ARCHES)or not isinstance(architectures,dict)or not set(selected)<=set(architectures)or not set(architectures)<=set(ARCHES):raise ValueError('the selected native test bundle inputs are required')
    validator=regular(plan['validation_cli']['path'])
    if sha(validator)!=plan['validation_cli']['sha256']:raise ValueError('native validation CLI hash differs')
    baseline=published.get('baseline_images')
    if not isinstance(baseline,dict) or len(baseline)!=11:raise ValueError('all eleven fixed baseline platform images are required')
    expected={r['image'].split('@',1)[0]:{**r,'_exact_two':True} for r in published['images'].values()}
    expected.update({r['image'].split('@',1)[0]:{**r,'_exact_two':False} for r in baseline.values()})
    if len(expected)!=19:raise ValueError('fresh and baseline image identities overlap')
    out=Path(output)
    if out.exists() and any(out.iterdir()):raise ValueError('test bundle output must be fresh')
    out.mkdir(parents=True,exist_ok=True)
    # Validate ALL fixed inputs before constructing either deliverable.
    for arch in selected:
        verify_asset_set(architectures[arch],cnb,arch)
        archive=next(item for item in architectures[arch] if item['name']=='offline-packages/rainbond-images-'+arch+'.tar.zst')
        verify_oci_archive(archive['path'],expected,arch)
    results={}
    for arch in selected:
        folder=out/(tag+'-'+arch);folder.mkdir()
        assets=architectures[arch]
        for item in assets:
            target=folder/safe_name(item['name']);target.parent.mkdir(parents=True,exist_ok=True)
            mode=0o755 if item['name'] in ('roi','verify-cnb','test-install.sh','offline-packages/install.sh') else 0o644
            source=Path(item['path'])
            if source.stat().st_mode&0o777==mode:
                try:os.link(source,target)
                except OSError:shutil.copyfile(source,target)
            else:shutil.copyfile(source,target)
            target.chmod(mode)
            if item['name']=='cluster.yaml.example':
                # User receives actual architecture and unchanged descriptor key, not developer placeholders.
                text=target.read_text().replace('${BUNDLE_ARCHITECTURE}',arch).replace('${CNB_DESCRIPTOR_RELEASE}',cnb['release'])
                target.unlink();target.write_text(text);target.chmod(mode)
        offline=folder/'offline-packages'
        (offline/'cnb-release.json').write_bytes(cnb_bytes)
        (offline/'cnb-release.json.sha256').write_text(plan['cnb_manifest']['sha256']+'  cnb-release.json\n')
        # This is the ORIGINAL ROI LoadCNBRelease/VerifyPackage implementation in a separate native CLI.
        subprocess.run([str(validator.resolve()),str(offline.resolve()),cnb['release']],check=True,capture_output=True,text=True)
        manifest={'schema_version':1,'kind':'rainbond-platform-test-bundle','test_only':True,'architecture':arch,
                  'platform_tag':tag,'roi_source_commit':plan['roi_source_commit'],'platform_provenance_sha256':plan['published']['sha256'],'platform_images':published['images'],
                  'cnb_snapshot':cnb['snapshot'],'cnb_descriptor_release':cnb['release'],
                  'cnb_manifest_sha256':plan['cnb_manifest']['sha256'],'formal_release':False,'git_tag_created':False,
                  'assets':[{'name':a['name'],'sha256':sha(folder/a['name']),'input_sha256':a['sha256']} for a in assets]}
        (folder/'test-bundle.json').write_text(json.dumps(manifest,sort_keys=True,indent=2)+'\n')
        (folder/'platform-images.json').write_bytes(published_bytes)
        checks=[]
        for path in sorted(folder.rglob('*')):
            if path.is_file():checks.append(sha(path)+'  '+str(path.relative_to(folder)))
        (folder/'SHA256SUMS').write_text('\n'.join(checks)+'\n')
        archive=out/(folder.name+'.tar.zst')
        compressor=subprocess.Popen(['zstd','-T2','-1','-f','-o',str(archive)],stdin=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            with tarfile.open(fileobj=compressor.stdin,mode='w|',format=tarfile.PAX_FORMAT) as stream:
                stream.add(folder,arcname=folder.name,recursive=True)
        finally:compressor.stdin.close()
        error=compressor.stderr.read();status=compressor.wait()
        if status:raise ValueError('final test bundle compression failed')
        results[arch]={'name':archive.name,'sha256':sha(archive),'bytes':archive.stat().st_size,'platform_tag':tag,'cnb_snapshot':cnb['snapshot']}
    (out/'test-deliverables.json').write_text(json.dumps({'test_only':True,'artifacts':results},indent=2)+'\n')
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--plan',required=True);parser.add_argument('--output',required=True);parser.add_argument('--architecture',choices=ARCHES)
    args=parser.parse_args();print(json.dumps(assemble(json.loads(Path(args.plan).read_text()),args.output,args.architecture),indent=2))

if __name__=='__main__':main()

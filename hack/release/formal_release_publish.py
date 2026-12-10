#!/usr/bin/env python3
"""Recheck immutable candidate and real acceptance before public promotion."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sys

from dev_build_proof import canonical, require, sha
import release_build_proof as producer

sys.path.append(str(Path(__file__).resolve().parents[1] / 'cnb-release'))
import continuation_contract as c
import offline_inputs
import offline_wire
import workflow_receipts
from upgrade_release_gate import artifact_files

REPO = 'goodrain/rainbond'
REGISTRY_CREDENTIALS = frozenset(('CNB_REGISTRY_USERNAME', 'CNB_REGISTRY_PASSWORD',
    'DOCKER_USERNAME', 'DOCKER_PASSWORD', 'DOMESTIC_DOCKER_USERNAME', 'DOMESTIC_DOCKER_PASSWORD'))


@contextmanager
def anonymous_verification(environment):
    # Verification subprocesses retain GitHub read access, never registry writes.
    saved = {name: os.environ.pop(name) for name in REGISTRY_CREDENTIALS if name in os.environ}
    try:
        yield {key: value for key, value in environment.items() if key not in REGISTRY_CREDENTIALS}
    finally:
        os.environ.update(saved)


def image_selection(environment, work, required=False, published=False):
    import cnb_image_publish as images
    selection = work/'cnb-image-selection.json'
    if required or published:
        require(selection.is_file() and not selection.is_symlink(),
                'approval requires the original pre-approval image selection; never select latest again')
    if selection.exists():
        return images.verify_selection(environment['TAG'], work/'cnb-release.json', work/'cnb-lock.json', selection, env=environment, published=published)
    return images.capture_selection(environment['TAG'], work/'cnb-release.json', work/'cnb-lock.json', selection, env=environment)


def publish_selected_images(environment, work):
    import cnb_image_publish as images
    return images.publish_selection(environment['TAG'], work/'cnb-release.json', work/'cnb-lock.json',
        work/'cnb-image-selection.json', work/'cnb-image-publication.json', env=environment)


def artifact(identity, name, filename, reader, *, with_digest=False):
    rows=[]
    for page in range(1, 11):
        batch=reader.api(f'/repos/{REPO}/actions/runs/{identity["run_id"]}/artifacts?per_page=100&page={page}')['artifacts']
        rows.extend(row for row in batch if row.get('name')==name)
        if len(batch)<100:break
    require(len(rows)==1, 'one original '+name+' artifact is required')
    row=rows[0]
    require(type(row.get('id'))is int and row['id']>0 and row.get('expired')is False
            and type(row.get('size_in_bytes'))is int and 0<row['size_in_bytes']<=workflow_receipts.MAX_ZIP,
            'original installation artifact is missing or exceeds bounds')
    base=f'/repos/{REPO}/actions/artifacts/{row["id"]}'
    raw=reader.public(offline_inputs.storage_redirect(reader.api(base+'/zip')['redirect']),row['size_in_bytes'])
    require(len(raw)==row['size_in_bytes'] and 'sha256:'+sha(raw)==row.get('digest'), 'installation artifact ZIP differs')
    _, body=workflow_receipts.metadata(raw,filename)
    ref={'kind':'github_artifact','repository':REPO,'run_id':identity['run_id'],'attempt':identity['attempt'],
         'artifact_id':row['id'],'name':name,'file':filename,'sha256':sha(body),'size':len(body)}
    value=artifact_files(ref,identity,reader)(filename)
    return (value,sha(body))if with_digest else value


def verify_installations(proof, reader, image_digest=None, *, entrypoints_sha256=None):
    identity=proof['producer'];records=reader.records(identity);results={}
    image_digest=image_digest or(lambda image:producer.command(['crane','digest',image]).decode().strip())
    from install_smoke import installed_pods, ROLES as INSTALL_ROLES
    index_record,index_sha=artifact(identity,f'standalone-index-{identity["attempt"]}','manifest.json',reader,with_digest=True)
    children={r['platform']['architecture']:r['digest']for r in index_record.get('manifests',[])
              if r.get('platform',{}).get('os')=='linux' and r['platform'].get('architecture')in('amd64','arm64')}
    require(set(children)=={'amd64','arm64'},'both original standalone native outputs required')
    chart=None;index=None
    for arch in ('amd64','arm64'):
        jobs=[j for j in records['jobs']if j.get('name')in ('install ('+arch+')','smoke / install ('+arch+')')]
        require(len(jobs)==1,'both original actual installation jobs are required')
        c.validate_jobs(records,identity,{arch:jobs[0]['id']},final_parent=True)
        row=artifact(identity,f'install-smoke-{arch}-{identity["attempt"]}','install-smoke.json',reader)
        expected_identity={k:v for k,v in identity.items()if k!='workflow_path'}
        require(row.get('kind')=='rainbond-standalone-install-smoke' and row.get('version')==proof['tag']
                and row.get('architecture')==arch and row.get('producer')==expected_identity
                and row.get('console_sha')==proof['source_origins']['rainbond-console']['commit']
                and re.fullmatch('[a-f0-9]{40}',row.get('standalone_chart_sha',''))
                and row.get('test_only')is False
                and all(row.get(k)is True for k in ('actual_install_executed','installer_executed','platform_deployed','ready','api_reachable','console_reachable')),
                'real same-source standalone installation is required')
        require(re.fullmatch('[a-f0-9]{64}',row.get('entrypoints_sha256',''))
                and(entrypoints_sha256 is None or row['entrypoints_sha256']==entrypoints_sha256),
                'actual installation must execute the exact public candidate script')
        image=row.get('image',{});tag='registry.cn-hangzhou.aliyuncs.com/goodrain/rainbond:'+proof['tag']+'-k3s'
        require(image.get('tag')==tag and re.fullmatch('sha256:[a-f0-9]{64}',image.get('index_digest',''))
                and re.fullmatch('sha256:[a-f0-9]{64}',image.get('native_digest',''))
                and image.get('reference')=='registry.cn-hangzhou.aliyuncs.com/goodrain/rainbond@'+image['native_digest']
                and image['index_digest']=='sha256:'+index_sha and image_digest(tag)==image['index_digest'],'advertised standalone tag changed after actual installation')
        source=artifact(identity,'standalone-digest-'+arch,'standalone-source.json',reader)
        require(source.get('VERSION')==proof['tag'] and source.get('ARCH')==arch
                and source.get('IMAGE_DIGEST')==image['native_digest'] and children[arch]==image['native_digest']
                and source.get('CONSOLE_SHA')==row['console_sha'] and source.get('CHART_SHA')==row['standalone_chart_sha']
                and source.get('producer',{}).get('GITHUB_RUN_ID')==str(identity['run_id'])
                and source.get('producer',{}).get('GITHUB_RUN_ATTEMPT')==str(identity['attempt'])
                and source.get('producer',{}).get('GITHUB_SHA')==identity['source_sha'], 'standalone source differs from the original native build')
        require(index in (None,image['index_digest']) and chart in (None,row['standalone_chart_sha']),
                'native installs must use one index and standalone chart source')
        index=image['index_digest'];chart=row['standalone_chart_sha']
        pods=row.get('pods',{})
        require(isinstance(pods,dict) and set(pods)==set(INSTALL_ROLES)
                and all(isinstance(group,list) and group and all(isinstance(pod,dict) for pod in group) for group in pods.values()),
                'actual API/Console/MQ installation Pod lists required')
        actual=installed_pods({'items':[p for group in pods.values()for p in group]},proof['tag'])
        for role,platform_role in INSTALL_ROLES.items():
            conversion=artifact(identity,f'esgz-{platform_role}-{identity["attempt"]}','esgz.json',reader)
            expected=proof['images'][platform_role]
            require(conversion.get('kind')=='rainbond-esgz-conversion' and conversion.get('version')==proof['tag']
                    and conversion.get('producer')==identity and conversion.get('source_image')==expected['image']
                    and conversion.get('source_native',{}).get(arch)==expected['children'][arch].rsplit('@',1)[1]
                    and conversion.get('source_config_digest',{}).get(arch)==expected['configs'][arch]
                    and conversion.get('test_only')is False and conversion.get('ready')is True,
                    'actual eStargz conversion must bind the original producer')
            native=conversion.get('output',{}).get('native',{}).get(arch,{})
            require(native.get('config_digest')==expected['configs'][arch]
                    and re.fullmatch('sha256:[a-f0-9]{64}',native.get('manifest_digest','')),
                    'eStargz conversion changed the native image configuration')
            esgz_tag='registry.cn-hangzhou.aliyuncs.com/goodrain/'+platform_role+':'+proof['tag']+'-esgz'
            require(image_digest(esgz_tag)==conversion['output']['index_digest'],'advertised eStargz tag changed after installation')
            allowed={native['manifest_digest'],native['config_digest'],conversion['output']['index_digest']}
            for pod in actual[role]:
                for state in pod['status']['containerStatuses']:
                    if state['name']!=role:continue
                    digest=re.search('sha256:[a-f0-9]{64}$',state.get('imageID',''))
                    require(digest is not None and digest.group()in allowed,'installed Pod imageID differs from accepted candidate')
        results[arch]=row
    require(results['amd64']['image']['native_digest']!=results['arm64']['image']['native_digest'],
            'the two architectures cannot use one native image')
    return results


def attach(tag, paths, run=producer.command):
    release=json.loads(run(['gh','release','view',tag,'--repo',REPO,'--json','assets']))
    for path in paths:
        path=Path(path);existing=[a for a in release['assets']if a.get('name')==path.name]
        require(len(existing)<=1,'ambiguous existing release evidence')
        if existing:
            actual=run(['gh','api',f'repos/{REPO}/releases/assets/{existing[0]["id"]}','--header','Accept: application/octet-stream'])
            require(actual==path.read_bytes(),'existing release evidence differs; never overwrite acceptance')
        else:run(['gh','release','upload',tag,str(path),'--repo',REPO])


def verify(environment, work, *, selection_required=False, published_images_required=False):
    from formal_release_gate import validate_acceptance
    require(environment.get('GITHUB_REPOSITORY')==REPO and environment.get('GITHUB_REF')=='refs/heads/main'
            and environment.get('GITHUB_EVENT_NAME')=='workflow_dispatch','formal publication requires an official main dispatch')
    encoded=environment.get('PRODUCER_REF_AP','');acceptance=environment.get('ACCEPTANCE_REF_AP','')
    require(encoded and acceptance,'immutable producer_ref_ap and real acceptance_ref_ap are required; no legacy bypass')
    reader=offline_inputs.Resolver(work/'resolved',environment)
    proof=producer.fetch_reference(encoded,environment['TAG'],work/'original-producer',producer_only=True,resolver=reader)
    reference=producer.decode(encoded)
    import release_entrypoints
    release_entrypoints.fetch_from_verified(reference,proof,reader,work/'entrypoints')
    entrypoint_hash=sha((work/'entrypoints/entrypoints.json').read_bytes())
    installs=verify_installations(proof,reader,entrypoints_sha256=entrypoint_hash)
    receipt=validate_acceptance(offline_wire.decode_ref(acceptance),reference,proof,reader,
        entrypoints_sha256=sha((work/'entrypoints/entrypoints.json').read_bytes()))
    sources={name:row['commit']for name,row in proof['source_origins'].items()if row.get('kind')=='git'}
    manifest=reader.read(reference['offline_inputs']['online_manifest']);lock=reader.read(reference['offline_inputs']['lock'])
    require(sha(manifest)==proof['cnb_manifest_sha256'] and sha(lock)==proof['lock_sha256'], 'original CNB snapshot or lock differs')
    (work/'cnb-release.json').write_bytes(manifest);(work/'cnb-lock.json').write_bytes(lock)
    producer.write(work/'release-acceptance.json',receipt);producer.write(work/'install-acceptance.json',installs)
    producer.write(work/'release-inputs.json',{'producer_ref_ap':encoded,'acceptance_ref_ap':acceptance})
    image_selection(environment, work, required=selection_required, published=published_images_required)
    output=environment.get('GITHUB_OUTPUT')
    if output:
        with open(output,'a')as stream:
            stream.write('chart_sha='+sources['rainbond-chart']+'\nconsole_sha='+sources['rainbond-console']+'\n')
    return proof


def preflight_release(tag, proof, api):
    target=proof['source_origins']['rainbond']['commit']
    existing_tag=api('GET',f'repos/{REPO}/git/ref/tags/{tag}',missing=True)
    if existing_tag is not None:
        obj=existing_tag['object']
        for _ in range(4):
            if obj.get('type')=='commit':break
            require(obj.get('type')=='tag','unsupported release tag target')
            obj=api('GET',f'repos/{REPO}/git/tags/{obj["sha"]}')['object']
        require(obj.get('type')=='commit'and obj.get('sha')==target,'existing tag differs from accepted source')
    existing=api('GET',f'repos/{REPO}/releases/tags/{tag}',missing=True)
    if existing is not None:
        if existing.get('draft')is False:
            require(existing_tag is not None,'existing public Release is missing its accepted source tag')
        require(existing.get('tag_name')==tag and existing.get('prerelease')is False
                and(existing.get('draft')is False or existing.get('target_commitish')==target),
                'existing Release target or mode differs from acceptance')
    return existing_tag, existing


def publish_release(tag, proof, binding, paths, run=producer.command, api=None):
    if api is None:
        import release_entry
        api=release_entry.API(os.environ.get('GH_TOKEN'))
    existing_tag, existing = preflight_release(tag, proof, api)
    target=proof['source_origins']['rainbond']['commit']
    if existing is None:
        args=['gh','release','create',tag,'--repo',REPO,'--draft','--target',target,'--title',tag]
        notes=binding.get('release_notes','')
        if notes:
            notes_file=Path(paths[0]).parent/'release-notes.md';notes_file.write_text(notes)
            args+=['--notes-file',str(notes_file)]
        else:args+=['--generate-notes']
        run(args)
    # All original evidence is attached and byte-checked while the release is a
    # draft. Upload failures cannot leave a newly public release without proof.
    attach(tag,paths,run)
    if existing is None or existing.get('draft')is True:
        run(['gh','release','edit',tag,'--repo',REPO,'--draft=false'])
    run(['gh','workflow','run','trigger-downstream-releases.yml','--repo',REPO,'--ref','main',
         '-f','tag='+tag,'-f',f'rainbond_release_url=https://github.com/{REPO}/releases/tag/{tag}',
         '-f','console_target='+proof['source_origins']['rainbond-console']['commit'],
         '-f','ui_target='+proof['source_origins']['rainbond-ui']['commit'],
         '-f','operator_target='+proof['source_origins']['rainbond-operator']['commit']])


def promote(environment,work):
    selection=work/'cnb-image-selection.json'
    require(selection.is_file() and not selection.is_symlink(),
            'approval requires the original pre-approval image selection; never select latest again')
    with anonymous_verification(environment) as public:
        proof=verify(public,work,selection_required=True)
    binding=producer.load(work/'original-producer/offline-source-bindings.json')
    import release_entry
    api=release_entry.API(environment.get('GH_TOKEN'))
    _,existing=preflight_release(proof['tag'],proof,api)
    if existing is None or existing.get('draft')is True:
        for owner,row in proof['source_origins'].items():
            if row.get('kind')!='git':continue
            now=api('GET',f'repos/goodrain/{owner}/commits/main')
            require(now.get('sha')==row['commit'],'reviewed source main moved; rebuild and accept the new candidate')
    publish_selected_images(environment,work)
    manifest=work/'cnb-release.json'
    checksum=work/'cnb-release.json.sha256';checksum.write_text(sha(manifest.read_bytes())+'  cnb-release.json\n')
    files=[manifest,checksum,work/'cnb-lock.json',work/'release-acceptance.json',work/'install-acceptance.json',
           work/'release-inputs.json',work/'original-producer/release-provenance.json',
           work/'cnb-image-selection.json',work/'cnb-image-publication.json']
    files.extend(sorted(p for p in (work/'entrypoints').iterdir()if p.is_file()))
    sums=work/'acceptance-sha256.txt';sums.write_text(''.join(sha(p.read_bytes())+'  '+p.name+'\n'for p in files))
    publish_release(environment['TAG'],proof,binding,files+[sums],api=api)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=('verify','publish'));parser.add_argument('--work',required=True)
    parser.add_argument('--require-image-selection',action='store_true',help='Revalidate the original pre-approval selection without querying latest')
    parser.add_argument('--require-published-images',action='store_true',help='Read back every selected platform tag before changing public entrypoints')
    args=parser.parse_args();work=Path(args.work);work.mkdir(parents=True,exist_ok=True)
    if args.command=='publish':promote(os.environ,work)
    else:verify(os.environ,work,selection_required=args.require_image_selection, published_images_required=args.require_published_images)


if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError)as error:
        raise SystemExit('formal publication rejected: '+(str(error)if isinstance(error,ValueError)else type(error).__name__))from None

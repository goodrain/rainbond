"""Select only exact original Noble roles; the full audited recipe stays immutable."""
import copy
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

import noble_repair as audited
import runtime_vendor
import runtime_roles
import remaining_helpers
from noble_repair import (load_recipe, native, COMPILER, HERE, compile_source,
                         verify_target_contract, checked, _blob, _path,
                         LAYERS_LABEL, php_repair, replace_layout_layers,
                         RECIPE_VERSION, file_sha, canonical)

GO_PARENT_REVIEW_PATH = HERE / 'reviewed-go-4.23.7-parent.json.gz'
GO_PARENT_REVIEW_SHA256 = 'be886f81477ad9868cc5087c0fbed18d13536981138f73156668860e2f5e2cfa'


def load_go_parent_review():
    raw = GO_PARENT_REVIEW_PATH.read_bytes()
    if hashlib.sha256(raw).hexdigest() != GO_PARENT_REVIEW_SHA256:
        raise ValueError('reviewed Go parent source profile changed')
    data = json.loads(gzip.decompress(raw))
    if (data.get('schema_version') != 1 or data.get('kind') != 'exact-reviewed-paketo-go-source-security-repair'
            or data.get('native_rebuild_and_strict_scan_required') is not True
            or data.get('actual_native_pass_claimed') is not False
            or set(data.get('architectures', {})) != {'amd64', 'arm64'}):
        raise ValueError('reviewed Go source profile cannot assert native success')
    return data


def go_parent_marker(data):
    return {'image': data['image'], 'profile_sha256': GO_PARENT_REVIEW_SHA256,
            'source_reviews_sha256': hashlib.sha256(canonical(data['source_reviews'])).hexdigest()}


def materialize_go_review(recipe, marker):
    data = load_go_parent_review()
    if marker != go_parent_marker(data):
        raise ValueError('Go source repair requires its exact reviewed profile binding')
    result = copy.deepcopy(recipe)
    for kind in ('roles', 'targets'):
        result[kind] = [row for row in result[kind] if row['role'] != 'buildpack-go']
        for architecture in ('amd64', 'arm64'):
            native = data['architectures'][architecture]
            result[kind].extend(copy.deepcopy([native['role']] if kind == 'roles' else native['targets']))
    return result


def role_name(value):
    return value[len('buildpack-'):] if value.startswith('buildpack-') else value


def source_key(target):
    return target['source_url'],target['source_commit'],target.get('runtime_original_metadata_sha256')


def bind_generated(compiled,originals):
    """Fan out one compiled result only to its original source+metadata+path peers."""
    bindings={(source_key(t),t['image_path']):t['runtime_generated'] for t in compiled if t.get('runtime_generated') is not None}
    for target in originals:
        item=bindings.get((source_key(target),target['image_path']))
        if item is not None:target['runtime_generated']=copy.deepcopy(item)


def inputs(buildpacks,runtime_inputs=None):
    if not isinstance(buildpacks, dict):
        raise ValueError('buildpack selections must be an object')
    recipe = audited.load_recipe()
    upstream = {}
    for row in recipe['roles']:
        name = role_name(row['role'])
        if name in upstream and upstream[name] != row['image']:
            raise ValueError('audited native roles disagree on their upstream image')
        upstream[name] = row['image']
    selected = {}
    for name, original in upstream.items():
        if name not in buildpacks:
            continue
        row = buildpacks.get(name)
        if not isinstance(row, dict) or not isinstance(row.get('image'), str) or not re.fullmatch(r'[a-z0-9./_:-]+@sha256:[a-f0-9]{64}', row['image']):
            raise ValueError('every original role needs an actual immutable upstream selection')
        if row['image'] == original:
            selected[name] = original
    reviewed_go = load_go_parent_review()
    go_marker = None
    if buildpacks.get('go', {}).get('image') == reviewed_go['image']:
        selected['go'] = reviewed_go['image']
        go_marker = go_parent_marker(reviewed_go)
        recipe = materialize_go_review(recipe, go_marker)
    helper_marker = remaining_helpers.select(buildpacks)
    if helper_marker is not None:
        selected.update(helper_marker['images'])
        recipe = remaining_helpers.materialize(recipe, helper_marker)
    if runtime_inputs is not None:
        runtime_roles.validate(runtime_inputs,buildpacks)
        for name in runtime_inputs['roles']:selected[name]=buildpacks[name]['image']
    if not selected:
        return None
    result = {'recipe_version': audited.RECIPE_VERSION,
              'recipe_sha256': audited.file_sha(audited.HERE / 'noble-remediation.json'),
              'compiler_image': recipe['compiler_image'], 'upstream_images': selected}
    if go_marker is not None:
        result['reviewed_go_parent'] = go_marker
    if helper_marker is not None:
        result['reviewed_remaining_helpers'] = helper_marker
    if runtime_inputs is not None:
        result.update(selection_kind='controlled-runtime-data',runtime_inputs_sha256=hashlib.sha256(canonical(runtime_inputs)).hexdigest())
        return result
    if selected != upstream:
        result.update(selection_kind='audited-subset', selected_targets_sha256={
            arch: hashlib.sha256(canonical([row for row in recipe['targets']
                if row['architecture'] == arch and role_name(row['role']) in selected])).hexdigest()
            for arch in ('amd64', 'arm64')})
    return result


def build(lock, architecture, work_dir, registry):
    selected = inputs(lock.get('buildpacks'),lock.get('runtime_inputs'))
    if selected is None or lock.get('noble_repair') != selected:
        raise ValueError('native repair requires the exact selected original scope')
    if selected.get('selection_kind')=='controlled-runtime-data':
        recipe=runtime_roles.materialize(lock['runtime_inputs'],lock['buildpacks'],architecture,Path(work_dir).parent/(Path(work_dir).name+'-content'))
        return _build_selected(lock,architecture,work_dir,registry,recipe=recipe)
    if selected.get('selection_kind') != 'audited-subset':
        return audited.build(lock, architecture, work_dir, registry)
    return _build_selected(lock, architecture, work_dir, registry)


def _build_selected(lock,architecture,work_dir,registry,recipe=None):
    recipe=load_recipe() if recipe is None else recipe;native(architecture)
    content=copy.deepcopy(lock);snapshot=content.pop('snapshot',None)
    if not isinstance(snapshot,str) or hashlib.sha256(json.dumps(content,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()[:16]!=snapshot:
        raise ValueError('Noble repair requires a complete valid immutable dependency lock')
    if not isinstance(registry,str) or not re.fullmatch(r'(?:127\.0\.0\.1|localhost):[0-9]{1,5}/[a-z0-9/_-]+',registry):
        raise ValueError('source rebuilds may push only to the caller-owned anonymous loopback registry')
    plan = inputs(lock['buildpacks'],lock.get('runtime_inputs'))
    if plan is None or lock.get('noble_repair') != plan or plan.get('selection_kind') not in ('audited-subset','controlled-runtime-data'):
        raise ValueError('partial repair must bind its exact selected original targets to the lock')
    if plan.get('reviewed_go_parent') is not None:
        recipe = materialize_go_review(recipe, plan['reviewed_go_parent'])
    if plan.get('reviewed_remaining_helpers') is not None:
        recipe = remaining_helpers.materialize(recipe, plan['reviewed_remaining_helpers'])
    names = set(plan['upstream_images'])
    roles=[row for row in recipe['roles'] if row['architecture']==architecture and role_name(row['role']) in names]
    targets=[row for row in recipe['targets'] if row['architecture']==architecture and role_name(row['role']) in names]
    if {role_name(row['role']) for row in roles} != names or any(not any(t['role'] == row['role'] for t in targets) for row in roles):
        raise ValueError('every selected original role requires its complete audited native target set')
    for role in roles:
        name=role['role'].removeprefix('buildpack-')
        if lock['buildpacks'].get(name,{}).get('image')!=role['image']:
            raise ValueError('Noble upstream role differs from its explicit audited image digest')
    compiler=recipe['compiler_image']
    if not COMPILER.fullmatch(compiler):raise ValueError('Noble source compiler must be the exact official Go1.27.4 image')
    work=Path(work_dir).resolve()
    if work.exists() and any(work.iterdir()):raise ValueError('Noble repair directory must be fresh and empty')
    work.mkdir(parents=True,exist_ok=True,mode=0o700)
    auth=work/'auth';auth.mkdir(mode=0o700);(auth/'config.json').write_text('{"auths":{}}\n')
    environment={key:value for key,value in os.environ.items() if not key.startswith('GIT_')}
    environment.update(DOCKER_CONFIG=str(auth),GIT_CONFIG_GLOBAL='/dev/null',GIT_CONFIG_NOSYSTEM='1',GIT_TERMINAL_PROMPT='0')
    cache=work/'go-cache';cache.mkdir()
    groups={}
    for item in targets:
        groups.setdefault(source_key(item),{})[item['image_path']]=item
    binaries={};sources=[]
    for number,unique in enumerate(groups.values()):
        members=list(unique.values())
        rebuilt,evidence=compile_source(members,recipe,compiler,work/('source-'+str(number)),work/('out-'+str(number)),cache,environment,architecture)
        bind_generated(members,targets)
        for observed in targets:
            if source_key(observed)==source_key(members[0]):
                name = PurePosixPath(observed['image_path']).name
                verify_target_contract(observed, (work / ('out-'+str(number)) / (name+'-buildinfo.txt')).read_text(),
                                         (work / ('out-'+str(number)) / (name+'-default-godebug.txt')).read_text().strip(), recipe,
                                         work / ('out-'+str(number)) / 'modules.json')
        binaries.update(rebuilt);sources.append(evidence)
    outputs={}
    for number,role in enumerate(roles):
        name=role['role'].removeprefix('buildpack-');selected=[item for item in targets if item['role']==role['role']]
        layout=work/('oci-'+name)
        checked(['crane','pull','--platform','linux/'+architecture,'--format=oci',role['child'],layout],environment=environment)
        index=json.loads((layout/'index.json').read_text())
        if len(index.get('manifests',[]))!=1 or index['manifests'][0]['digest']!=role['child'].rsplit('@',1)[1]:
            raise ValueError('native upstream OCI manifest differs from the audited child')
        manifest=json.loads(_blob(layout,index['manifests'][0]).read_text());config=json.loads(_blob(layout,manifest['config']).read_text())
        if config.get('os')!='linux' or config.get('architecture')!=architecture:raise ValueError('Noble upstream config does not match its native target')
        changes={};packs=json.loads(config['config']['Labels'][LAYERS_LABEL])
        for diff in sorted({item['original_layer_diff_id'] for item in selected}):
            members=[item for item in selected if item['original_layer_diff_id']==diff];position=config['rootfs']['diff_ids'].index(diff)
            descriptor=manifest['layers'][position]
            if any(item['original_layer_descriptor']!=descriptor for item in members):raise ValueError('original layer bytes differ from the audited descriptor')
            original=_blob(layout,descriptor)
            for item in members:
                metadata=packs[item['buildpack_id']][item['buildpack_version']]
                if metadata.get('layerDiffID')!=diff or metadata.get('api')!=item['api'] or metadata.get('targets')!=item['targets']:
                    raise ValueError('original BP identity/API/targets/locator changed')
            output=work/('layer-'+name+'-'+str(position)+'.tar.gz')
            package_files={_path(item['image_path']):binaries[_path(item['image_path'])] for item in members}
            for item in members:
                prefix=_path(item['image_path']).rsplit('/bin/',1)[0]+'/'
                package_files.update({path:value for path,value in binaries.items() if path.startswith(prefix) and path not in package_files})
            patched=runtime_vendor.replace_layer(original,members,package_files,output)
            changes[diff]={**patched,'path':str(output)}
        provenance={'schema_version':1,'recipe_version':RECIPE_VERSION,'recipe_sha256':file_sha(HERE/'noble-remediation.json'),
                    'architecture':architecture,'snapshot':snapshot,'upstream_image':role['image'],'upstream_child':role['child'],
                    'compiler_image':compiler,'complete':True,'targets':[item['image_path'] for item in selected],
                    'original_dirty_artifacts':[{'path':item['image_path'],'sha256':item['sha256'],'assessment':item['original_dirty_assessment']} for item in selected if 'original_dirty_assessment' in item],
                    'source_records':sources}
        if name == 'go' and plan.get('reviewed_go_parent') is not None:
            provenance['reviewed_go_parent'] = plan['reviewed_go_parent']
        if name in (plan.get('reviewed_remaining_helpers') or {}).get('images', {}):
            provenance['reviewed_remaining_helpers'] = plan['reviewed_remaining_helpers']
        expected=replace_layout_layers(layout,changes,provenance,architecture)
        target=registry+'/'+name+':noble-security-'+snapshot+'-'+architecture
        try:checked(['crane','digest',target],environment=environment)
        except RuntimeError as error:
            if not any(token in str(error) for token in ('404','MANIFEST_UNKNOWN','NAME_UNKNOWN')):raise
        else:raise ValueError('loopback candidate target already exists')
        checked(['crane','push',layout,target],environment=environment)
        if checked(['crane','digest',target],environment=environment)!=expected:raise ValueError('rebuilt native candidate differs from its physical OCI manifest')
        record={**provenance,'image':target+'@'+expected,'layers':changes}
        (work/(name+'-result.json')).write_bytes(canonical(record));outputs[name]=record
    result={'schema_version':1,'snapshot':snapshot,'architecture':architecture,'recipe_version':RECIPE_VERSION,
            'recipe_sha256':file_sha(HERE/'noble-remediation.json'),'complete':True,'images':{name:row['image'] for name,row in outputs.items()},
            'roles':outputs,'final_composite_scan_and_native_apps_required':True}
    result.update(selection_kind=plan['selection_kind'], full_recipe_applied=False,
                  selected_roles=sorted(names), selected_targets=[item['image_path'] for item in targets],
                  source_binding_sha256=plan.get('runtime_inputs_sha256') or plan['selected_targets_sha256'][architecture])
    (work/'result.json').write_bytes(canonical(result));return result

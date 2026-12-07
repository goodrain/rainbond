"""Reviewed npm port.3 / PNPM port.2 in the normal source build path."""
import copy
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import re
import shutil
import tomllib
import tarfile

import php_repair

HERE = Path(__file__).resolve().parent
ASSETS = HERE / 'runtime-vendor'
ASSET_NAMES = ('node-port3/payload.tgz', 'node-port3/runtime-profile.json',
               'node-port3/node-engine-8.12.3.patch.gz', 'node-port3/node-engine-8.12.4.patch.gz',
               'node-port3/node-engine-8.13.0.patch.gz', 'pnpm-port2/payload.tgz',
               'pnpm-port2/runtime-profile.json', 'pnpm-port2/pnpm-install.patch.gz',
               'provenance/npm-recipe.json', 'provenance/npm-build.py',
               'provenance/npm-build-result.json', 'provenance/pnpm-build.py',
               'provenance/pnpm-build-result.json', 'provenance/origin.json',
               'provenance/npm-tar8-port.patch.gz', 'provenance/npm-registry.json',
               'provenance/tar-registry.json', 'provenance/pnpm-tar8-adapter.patch.gz')
SOURCE_FILES = ('runtime_vendor.py', 'runtime-vendor/contract.json',
                'reviewed-java-22.12-parent.json.gz',
                'reviewed-go-4.23.7-parent.json.gz',
                'remaining_helpers.py', 'reviewed-remaining-helpers.json.gz',
                *('runtime-vendor/' + name for name in ASSET_NAMES))
NODE_URL = 'https://github.com/paketo-buildpacks/node-engine'


def regular(root, name):
    root = Path(root)
    path = root / name
    if root.is_symlink() or path.is_symlink() or not path.is_file():
        raise ValueError('reviewed runtime input is missing or linked: ' + name)
    if any(p.is_symlink() for p in path.parents if p != root and root in p.parents):
        raise ValueError('reviewed runtime input parent is linked: ' + name)
    return path


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def load_contract(assets=ASSETS):
    data = json.loads(regular(assets, 'contract.json').read_text())
    if data.get('schema_version') != 1 or set(data.get('assets_sha256', {})) != set(ASSET_NAMES):
        raise ValueError('reviewed runtime asset closure is incomplete')
    for name, expected in data['assets_sha256'].items():
        if digest(regular(assets, name)) != expected:
            raise ValueError('reviewed runtime asset SHA256 differs: ' + name)
    return data


def validate_pnpm(pnpm, contract):
    profile = json.loads(regular(ASSETS, contract['profile']).read_text())
    if (pnpm.get('version') != profile['version']
            or pnpm.get('uri') != 'https://registry.npmjs.org/pnpm/-/pnpm-' + profile['version'] + '.tgz'
            or pnpm.get('checksum') != 'sha512:' + profile['original_checksums']['sha512']):
        raise ValueError('PNPM SDK is outside the reviewed port.2 version/URI/checksum; review a new port explicitly')
    return profile


def validate_selection(buildpacks, pnpm, sources, runtime_inputs=None):
    contract = load_contract()
    if runtime_inputs is not None:
        import runtime_roles, runtime_generation
        runtime_roles.validate(runtime_inputs,buildpacks);runtime_generation.validate_pnpm(pnpm)
        source=sources.get('pnpm-install',{});proof=runtime_inputs.get('pnpm_source',{})
        known=runtime_generation.templates()['sources'].get(proof.get('template'),{})
        if source.get('repository')!='goodrain/pnpm-install' or source.get('commit')!=proof.get('source_commit') or known.get('kind')!='pnpm' or proof.get('code_sha256')!=hashlib.sha256(runtime_generation.canonical(known['files'])).hexdigest():raise ValueError('PNPM source/API is outside controlled runtime inputs')
        return
    for name, image in contract['node_roles'].items():
        if name in buildpacks and buildpacks[name].get('image') != image:
            raise ValueError(name + ': Node source/SDK is outside the reviewed port.3 scope; review the new upstream explicitly')
    validate_pnpm(pnpm, contract['pnpm'])
    item = contract['pnpm']
    source = sources.get('pnpm-install', {})
    if source.get('repository') != item['repository'] or source.get('commit') != item['source_commit']:
        raise ValueError('PNPM source differs from the reviewed port.2 commit; review the new upstream explicitly')


def node_contract(targets):
    selected = [t for t in targets if t.get('source_url') == NODE_URL
                or t.get('buildpack_id') == 'paketo-buildpacks/node-engine']
    if not selected:
        return None
    if selected[0].get('runtime_generated') is not None:
        item=selected[0]['runtime_generated']
        if any(t.get('runtime_generated')!=item for t in selected):raise ValueError('generated Node target bindings differ')
        return item
    contract = load_contract()
    runtime=selected[0].get('runtime_source')
    if runtime is not None:
        import runtime_generation
        known=runtime_generation.templates()['sources'].get(runtime.get('template'),{})
        if known.get('kind')!='node' or runtime.get('code_sha256')!=hashlib.sha256(runtime_generation.canonical(known['files'])).hexdigest():raise ValueError('unknown Node source/API fingerprint')
        item=copy.deepcopy(contract['node'][known['version']]);item['source_commit']=selected[0]['source_commit'];return item
    item = contract['node'].get(selected[0].get('buildpack_version'))
    if (item is None or len(selected) != len(targets)
            or any(t.get('source_url') != NODE_URL or t.get('buildpack_id') != 'paketo-buildpacks/node-engine'
                   or t.get('source_commit') != item['source_commit']
                   or t.get('buildpack_version') != selected[0]['buildpack_version'] for t in selected)):
        raise ValueError('Node source differs from the reviewed port.3 contract')
    return item


def verify_files(source, mapping):
    for name, expected in mapping.items():
        if digest(regular(source, name)) != expected:
            raise ValueError('reviewed runtime source bytes differ: ' + name)


def stage(item, source):
    source = Path(source)
    verify_files(source, item['before'])
    added = set(item['after']) - set(item['before'])
    asset_names = {item['destination'] + '/' + n for n in ('runtime-profile.json', 'payload.tgz')}
    for name in added | asset_names:
        path = source / name
        if path.exists() or path.is_symlink() or any(p.is_symlink() for p in path.parents if p != source and source in p.parents):
            raise ValueError('reviewed runtime destination already exists or is linked: ' + name)
    environment = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    environment.update(GIT_CONFIG_GLOBAL='/dev/null', GIT_CONFIG_NOSYSTEM='1')
    patch = gzip.decompress(regular(ASSETS, item['patch']).read_bytes())
    if hashlib.sha256(patch).hexdigest() != item['patch_content_sha256']:
        raise ValueError('reviewed runtime patch content differs from its original source SHA256')
    for options in (['--check'], []):
        subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'apply', *options, '-'],
                       cwd=source, env=environment, input=patch, capture_output=True, check=True)
    destination = source / item['destination']
    destination.mkdir()
    for key, name in [('profile', 'runtime-profile.json'), ('payload', 'payload.tgz')]:
        (destination / name).write_bytes(regular(ASSETS, item[key]).read_bytes())
    verify_files(source, item['after'])


def stage_pnpm(source, locked_source, pnpm):
    contract = load_contract()['pnpm']
    if (locked_source.get('repository') != contract['repository']
            or locked_source.get('commit') != contract['source_commit']):
        raise ValueError('PNPM source differs from the reviewed port.2 commit')
    validate_pnpm(pnpm, contract)
    stage(contract, source)
    return contract


def stage_node(targets, source, output):
    item = node_contract(targets)
    if item is None:
        return None
    stage(item, source)
    (Path(output) / 'runtime-buildpack.toml').write_bytes((Path(source) / 'buildpack.toml').read_bytes())
    return item


def verify_node_source(item, source, changed=None, untracked=None):
    # Noble's separately verified module repair may change go.mod/go.sum.
    verify_files(source, {k: v for k, v in item['after'].items() if k not in ('go.mod', 'go.sum')})
    contract = load_contract()
    added = set(item['after']) - set(item['before'])
    for key, name in [('profile', 'runtime-profile.json'), ('payload', 'payload.tgz')]:
        path = item['destination'] + '/' + name
        expected=item['generated']['outputs_sha256'][name] if item.get('generated') else contract['assets_sha256'][item[key]]
        if digest(regular(source, path)) != expected:
            raise ValueError('reviewed Node runtime asset changed during compilation')
        added.add(path)
    if changed is not None and (set(changed) - set(item['before']) or set(untracked) != added):
        raise ValueError('Node compilation changed files outside the reviewed runtime/module set')


def node_package_files(targets, output):
    item = node_contract(targets)
    if item is None:
        return {}
    result = {}
    for t in targets:
        prefix = php_repair._path(t['image_path']).rsplit('/bin/', 1)[0]
        result[prefix + '/buildpack.toml'] = str(Path(output) / 'runtime-buildpack.toml')
        for key, name in [('profile', 'runtime-profile.json'), ('payload', 'payload.tgz')]:
            result[prefix + '/' + item['destination'] + '/' + name] = str(regular(Path(output)/'runtime-assets',name) if item.get('generated') else regular(ASSETS,item[key]))
    return result


def replace_layer(original, targets, binaries, destination):
    """Keep original layer headers/links; add only the sealed Node package files."""
    node_targets = [t for t in targets if t.get('buildpack_id') == 'paketo-buildpacks/node-engine']
    runs = {php_repair._path(t['image_path']): binaries[php_repair._path(t['image_path'])] for t in targets}
    if not node_targets:
        return php_repair.replace_layer(original, targets, runs, destination)
    item = node_contract(node_targets)
    files = {}
    for t in node_targets:
        prefix = php_repair._path(t['image_path']).rsplit('/bin/', 1)[0]
        files[prefix + '/buildpack.toml'] = ('metadata', t.get('runtime_original_metadata_sha256',item['before']['buildpack.toml']))
        for key, name in [('profile', 'runtime-profile.json'), ('payload', 'payload.tgz')]:
            files[prefix + '/' + item['destination'] + '/' + name] = ('asset',item['generated']['outputs_sha256'][name] if item.get('generated') else load_contract()['assets_sha256'][item[key]])
    if set(binaries) != set(runs) | set(files):
        raise ValueError('Node layer package files differ from the exact reviewed closure')
    for name, (kind, _) in files.items():
        expected = item['after']['buildpack.toml'] if kind == 'metadata' else files[name][1]
        if digest(binaries[name]) != expected:
            raise ValueError('Node layer replacement metadata/assets changed')
    # Reuse the existing exact executable verifier before writing package assets.
    php_repair.replace_layer(original, targets, runs, destination)
    patched = Path(destination).read_bytes()
    raw = io.BytesIO()
    found, all_names = set(), set()
    namespaces = {name.rsplit('/', 1)[0] for name, (kind, _) in files.items() if kind == 'asset'}
    parents = {str(parent) for name in files for parent in Path(name).parents if str(parent) != '.'}
    with tarfile.open(fileobj=io.BytesIO(patched), mode='r:gz') as src, tarfile.open(fileobj=raw, mode='w', format=tarfile.PAX_FORMAT) as out:
        for entry in src:
            name = php_repair._path(entry.name)
            if name in all_names:
                raise ValueError('duplicate original Node layer path')
            all_names.add(name)
            if any(name == prefix or name.startswith(prefix + '/') for prefix in namespaces):
                raise ValueError('original Node layer already contains the runtime asset namespace')
            if name in parents and not entry.isdir():
                raise ValueError('Node package parent is linked or not a directory')
            if name in files:
                kind, expected = files[name]
                if kind != 'metadata' or not entry.isreg() or hashlib.sha256(src.extractfile(entry).read()).hexdigest() != expected:
                    raise ValueError('original Node metadata/asset path differs from reviewed source')
                header = copy.copy(entry);body = Path(binaries[name]).read_bytes();header.size = len(body)
                header.pax_headers = {k: v for k, v in header.pax_headers.items() if k != 'size'}
                out.addfile(header, io.BytesIO(body));found.add(name)
                # Keep assets in this module's segment of a flattened CNB tar.
                prefix = name.rsplit('/', 1)[0] + '/'
                for asset, (asset_kind, _) in sorted(files.items()):
                    if asset_kind == 'asset' and asset.startswith(prefix):
                        body = Path(binaries[asset]).read_bytes();header = tarfile.TarInfo('/' + asset);header.mode = 0o644;header.size = len(body)
                        out.addfile(header, io.BytesIO(body))
            else:
                out.addfile(copy.copy(entry), src.extractfile(entry) if entry.isreg() else None)
        if found != {n for n, (kind, _) in files.items() if kind == 'metadata'}:
            raise ValueError('original Node buildpack metadata is missing')
    payload = raw.getvalue()
    Path(destination).write_bytes(gzip.compress(payload, mtime=0))
    return {'diff_id': php_repair.digest(payload), 'digest': 'sha256:' + digest(destination), 'size': Path(destination).stat().st_size}


def _apply_code_patch(item,source):
    """Keep fixed code hunks; metadata/profile are generated from locked inputs."""
    import runtime_generation as generation
    verify_files(source,{n:h for n,h in item['before'].items() if n!='buildpack.toml'})
    for name in set(item['after'])-set(item['before']):
        path=Path(source)/name
        if path.exists() or path.is_symlink():raise ValueError('runtime code destination already exists')
    raw=gzip.decompress(regular(ASSETS,item['patch']).read_bytes())
    if hashlib.sha256(raw).hexdigest()!=item['patch_content_sha256']:raise ValueError('reviewed code patch changed')
    parts=re.split(r'(?m)^--- ',raw.decode());selected=[]
    for part in parts:
        if not part:continue
        first=part.splitlines()[0]
        if first=='a/buildpack.toml':continue
        selected.append('--- '+part)
    patch=''.join(selected).encode()
    env={'PATH':'/usr/bin:/bin','LANG':'C','GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'}
    for flags in (['--check'],[]):subprocess.run(['git','-c','core.hooksPath=/dev/null','apply',*flags,'-'],cwd=source,input=patch,env=env,capture_output=True,check=True,timeout=30)


def _write_generated_constant(source,kind,profile_sha):
    if not re.fullmatch('[a-f0-9]{64}',profile_sha):raise ValueError('generated profile fingerprint malformed')
    name,package,constant=('runtime_npm_assets.go','nodeengine','runtimeNpmProfileSHA') if kind=='node' else ('runtime_pnpm_assets.go','pnpminstall','runtimePNPMProfileSHA')
    (Path(source)/name).write_text('package '+package+'\n\nconst '+constant+' = "'+profile_sha+'"\n')


def _generic_pnpm_asset_test(source):
    path=Path(source)/'runtime_pnpm_test.go';text=path.read_text();start=text.index('func TestRuntimePNPMSealedPort2Assets(');body=text[start:]
    if body.count('"10.34.9"')!=3 or 'len(r.profile.Files) != 1212' not in body:raise ValueError('reviewed PNPM asset test template changed')
    insertion='''\tsealedRaw, err := os.ReadFile(filepath.Join(current, "pnpm-security", "runtime-profile.json"))
\tif err != nil {
		t.Fatal(err)
	}
\tvar sealed runtimePNPMProfile
\tif err := json.Unmarshal(sealedRaw, &sealed); err != nil {
		t.Fatal(err)
	}
\tsealedVersion := sealed.Version
'''
    body=body.replace('\tlayer :=',insertion+'\tlayer :=',1).replace('"10.34.9"','sealedVersion').replace('len(r.profile.Files) != 1212','len(r.profile.Files) != len(sealed.Files)')
    path.write_text(text[:start]+body)


def stage_pnpm_current(source,locked_source,pnpm,cache=None,fetch=None,expected_source=None):
    import runtime_generation as generation
    if locked_source.get('repository')!='goodrain/pnpm-install' or not re.fullmatch('[a-f0-9]{40}',str(locked_source.get('commit',''))):raise ValueError('PNPM source provider/commit changed')
    generation.validate_pnpm(pnpm);proof=generation.attest_source(source,'pnpm')
    if expected_source is not None and any(proof.get(k)!=expected_source.get(k) for k in ('code_sha256','metadata_sha256','source_templates_sha256')):raise ValueError('PNPM source changed since input lock')
    proof['source_commit']=locked_source['commit'];proof['source_url']='https://github.com/goodrain/pnpm-install'
    item=copy.deepcopy(load_contract()['pnpm']);_apply_code_patch(item,source)
    output=Path(source)/'pnpm-security';output.mkdir();kwargs={'fetch':fetch} if fetch is not None else {}
    record=generation.generate_pnpm(pnpm,cache or Path(source).parent/'runtime-input-cache',output,proof,**kwargs)
    _write_generated_constant(source,'pnpm',record['outputs_sha256']['runtime-profile.json']);_generic_pnpm_asset_test(source)
    import release
    document=tomllib.loads((Path(source)/'buildpack.toml').read_text());metadata=document['metadata']
    for name in ('pnpm-security/runtime-profile.json','pnpm-security/payload.tgz'):
        if name not in metadata['include-files']:metadata['include-files'].append(name)
    metadata['rainbond-pnpm-runtime']={'identity':json.loads((output/'runtime-profile.json').read_text())['identity'],'profile-sha256':record['outputs_sha256']['runtime-profile.json'],'payload-sha256':record['outputs_sha256']['payload.tgz']}
    (Path(source)/'buildpack.toml').write_text(release.toml_text(document))
    item['before']['buildpack.toml']=proof['metadata_sha256'];item['after']={n:digest(Path(source)/n) for n in item['after']};item['generated']=record
    (Path(source).parent/(Path(source).name+'-runtime-generation.json')).write_bytes(generation.canonical(record));return item


def stage_node_current(targets,source,output,architecture,cache=None,fetch=None):
    import runtime_generation as generation
    import release
    proof=generation.attest_source(source,'node');first=targets[0];template=generation.templates()['sources'][proof['template']]
    expected=first.get('runtime_source')
    if expected is not None and any(proof.get(k)!=expected.get(k) for k in ('code_sha256','metadata_sha256','source_templates_sha256')):raise ValueError('Node source changed since input lock')
    if any(t.get('source_url')!=NODE_URL or t.get('buildpack_id')!='paketo-buildpacks/node-engine' or t.get('source_commit')!=first['source_commit'] for t in targets):raise ValueError('Node source target scope differs')
    item=copy.deepcopy(load_contract()['node'][template['version']]);item['source_commit']=first['source_commit'];item['before']['buildpack.toml']=proof['metadata_sha256'];_apply_code_patch(item,source)
    metadata=tomllib.loads(first.get('runtime_metadata_text',(Path(source)/'buildpack.toml').read_text()));generation.node_rows(metadata)
    source_metadata=tomllib.loads((Path(source)/'buildpack.toml').read_text())
    if generation.metadata_shape(metadata,'node')!=generation.metadata_shape(source_metadata,'node'):raise ValueError('embedded Node API differs from actual source')
    rows=generation.node_rows(metadata);proof['source_commit']=first['source_commit'];proof['source_url']=NODE_URL
    assets=Path(output)/'runtime-assets';assets.mkdir();kwargs={'fetch':fetch} if fetch is not None else {}
    record=generation.generate_node(rows,architecture,cache or Path(output).parent/'runtime-input-cache',assets,proof,**kwargs)
    destination=Path(source)/'npm-security';destination.mkdir()
    for name in ('runtime-profile.json','payload.tgz'):shutil.copyfile(assets/name,destination/name)
    _write_generated_constant(source,'node',record['outputs_sha256']['runtime-profile.json'])
    metadata['buildpack']['version']=first['buildpack_version'];meta=metadata['metadata'];meta['dependencies']=[r for r in meta['dependencies'] if r.get('id')!='node' or r in generation.node_rows(metadata)];meta['dependency-constraints']=[r for r in meta.get('dependency-constraints',[]) if r.get('id')!='node' or int(r['constraint'].split('.')[0])>=22]
    for name in ('npm-security/runtime-profile.json','npm-security/payload.tgz'):
        if name not in meta['include-files']:meta['include-files'].append(name)
    (Path(source)/'buildpack.toml').write_text(release.toml_text(metadata));(Path(output)/'runtime-buildpack.toml').write_bytes((Path(source)/'buildpack.toml').read_bytes())
    item['after']={n:digest(Path(source)/n) for n in item['after']};item['generated']=record
    for target in targets:target['runtime_generated']=item
    return item
